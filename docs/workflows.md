# CAO Workflows

A **workflow** is a saved, multi-step agent pipeline you author once and run on demand.
It drives one or more agent *steps* — fan work out across agents, collect their
results, and resume a run that was interrupted from a durable journal.

There are two authoring tiers:

- **Python script tier** (recommended, full power) — a `.py` program that drives agent
  steps through the `cao_workflow` shim. This is the **primary authoring path**: it
  supports real branching, concurrent fan-out, per-iteration Python over agent output,
  and parameterized inputs. The [`cao-workflow` skill](../skills/cao-workflow/SKILL.md)
  teaches it. (The old declarative `workflow-author` YAML skill is **retired**.)
- **YAML tier** (simpler, more limited) — a declarative list of steps, run one at a time.
  Each step's `next` says where the run goes: a step below it, the end of the run, or a
  decision whose cases each compare one field of an answer (see
  [Spec format versions](#spec-format-versions)). A step can also run or be skipped on one
  comparison (see [YAML step field: `when`](#yaml-step-field-when)). It is easier to author
  and lint, but its `parallel` / `pipeline` / `loop` modes are **reserved and not yet
  executable** in the current build (they validate as `pass_reserved`, they do not run). For
  loops, fan-out or more than one comparison at a time, write a script. YAML specs are made and edited in the web
  UI's workflow builder (see [Workflows in the Web UI](web-ui.md#workflows)), or over HTTP
  with `tier: "yaml"` on `POST /workflows` and `PUT /workflows/{name}`, behind the same
  guarded write path as Python specs (see [Workflows in the API overview](api.md#workflows)).
  The CLI verbs and the MCP authoring tools write Python specs only. They never send `tier`,
  and a test checks the request bodies the MCP tools send, so FR-10 still holds: no
  authoring tool asks the user to choose a format. `tier` is not a security boundary,
  though. Anything that can reach the HTTP routes can send it, and auth is off by default.

When in doubt, write a script.

For the shim-contract deep-dive (`run_step`/`emit_output`, retry/determinism, the
`reuse_terminal_id` trap), see
[docs/workflow-scripts-authoring-guide.md](workflow-scripts-authoring-guide.md).

## Quick start

Write a small script as a **draft file anywhere you like**, install it with
`cao workflow create` (which validates it before writing), and run it. You never write into
the workflows directory yourself:
`create` sends the draft's **text** to the server, which decides where the spec lands
through the guarded write path described in [The lifecycle](#the-lifecycle).

```python
# ./hello.py — a draft; its own path and name are yours and are not kept
from cao_workflow import run_step, emit_output

# Step 1 — a developer writes a note.
note = run_step("claude_code", "developer", "Write a one-line hello note. Return it only.")

# Step 2 — a reviewer critiques it (read-only role: it READS and RETURNS).
review = run_step("claude_code", "reviewer", f"Critique this note in one line: {note.output}")

emit_output({"note": note.output, "review": review.output})
```

For a task-specific ephemeral worker, import `ephemeral` and pass its frozen
declaration to `step` or `run_step` instead of an installed profile name:

```python
from cao_workflow import ephemeral, step

worker = ephemeral("log_triage", brief="Read the logs; report failures.", tools=["fs_read"])
report = step("claude_code", worker, "Check the build log.", recovery="idempotent")
```

This requires the operator to enable ephemeral agents; the operator's
`ephemeral.workflow_tool_ceiling`, which defaults to `fs_read` and `fs_list`,
bounds the child. A per-step `model=` override
is rejected: use `model_tier=` on `ephemeral()` instead. The script source is
part of plan approval, and the operator's `ephemeral` settings block and
`model_tiers` table join plan-v2's profile-set identity **when either block is
non-empty**. With both absent or empty, existing approvals remain valid. Changes
to a non-empty block require a new approval for new runs; resume keeps its frozen plan.
See [ephemeral agents](ephemeral-agents.md#from-a-workflow-script).

```bash
# create validates the draft, installs it under the name you give it, and prints the content_hash
cao workflow create hello --from-file ./hello.py

# run it by its stem, with a pre-announced run-id
cao workflow run hello --run-id hello-1
# -> refused: 403 approval_required, carrying the plan_id. This is by design — a plan
#    identifier does not exist until a run computes it. Present the plan_id to the user
#    and stop; approval is a human act (see Plan approval below).

# the USER approves at their terminal, then you run again
cao workflow approve plan-v1:<digest-from-the-refusal>
cao workflow run hello --run-id hello-1
```

The workflow is run **by its stem** (`hello`), so the name you pass to `create` must be a
bare name with no path separators — the draft file's own name is irrelevant. A same-stem
cross-tier collision (a `hello.yaml` beside the `hello.py` this creates) is refused by
`create` **before anything is written**. Writing the file into the workflows directory
yourself remains possible and is an explicitly acknowledged alternative with real costs —
see step 1 of [The lifecycle](#the-lifecycle) before choosing it.

## The lifecycle

Every workflow follows the same path. No step is optional.

1. **Author** — write the script as a **draft anywhere you like**, then install it through
   the guarded write path: `cao workflow create <name> --from-file <draft>` (to replace an
   existing spec: `cao workflow update <name> --from-file <draft> --expected-hash <hash>`,
   with the hash from `get <name>`). The draft's **text** is sent to the server and the
   **server** decides where the spec lands. Every protection lives on that path, and every
   check precedes any write, so a refusal leaves the filesystem byte-identical:
   - **path containment** — the write cannot land outside the spec directory, whatever the
     request asks for;
   - **a source size cap** — enforced before any file is created;
   - **validation + lint before the file exists** — CAO never writes a spec it would refuse
     to run, so a failed `create` wrote nothing;
   - **atomic publication** — `create` publishes a fully written temp inode with an atomic
     link and `update` atomically replaces, so a concurrent reader never sees a partial spec;
   - **a same-stem cross-tier pre-check** — creating `<name>.py` beside an existing
     `<name>.yaml` is refused up front; a raw write would succeed and leave a spec that
     every later `get`/`run` of `<name>` fails to reach with `TierCollisionError` — a file
     unreachable the moment it lands.

   `create` refuses to overwrite an existing spec (use `update`) and prints the new
   `content_hash`, which a later `update` requires.

   Writing the file into `~/.aws/cli-agent-orchestrator/workflows/` yourself is an
   explicitly acknowledged alternative, and it gives up every layer above: no path
   containment, no size cap, no pre-write validation or lint gate, no atomic publication
   (a reader can see the half-written file), and no tier-collision pre-check. It remains
   possible because the directory is yours; it is not the recommended path.
2. **Validate (mandatory gate)** — `create` and `update` validate the draft source
   server-side before writing. They refuse to write a spec with a blocking error. For a spec
   already installed in the workflows directory, `cao workflow validate <path>` runs the same
   linter; a relative `<path>` is resolved against that directory. Findings are **load-bearing**,
   not style nits:
   - **`import cli_agent_orchestrator` is banned.** The script runs in a separate
     subprocess and must reach CAO only over HTTP through the `cao_workflow` shim.
     Importing the server package breaks that boundary and fails validation.
   - **`random` / `time` / `datetime` / `uuid` warnings.** Resume **re-executes the
     script top-to-bottom** and replays journaled step results. Any nondeterministic
     value at module top level differs on replay and raises `ReplayDivergenceError`.
     Derive IDs from inputs, not from the clock or an RNG. (See the authoring guide for
     why there is no retry.)
   - **`missing-recovery-policy` is a blocking error.** A `step()` call that declares no
     `recovery=` fails validation. Two sibling warnings do not block:
     `unverifiable-recovery-policy` (a `step()` call passing `**kwargs`, where the linter
     cannot see whether a policy is inside) and `unenforced-recovery-policy` (a
     `recovery=` on `run_step`, which resume honours and the server validates with a
     `422`, but which the shim does not check before sending — so a typo fails that step
     mid-run rather than up front). See the authoring guide's recovery-policy section — a
     policy is a *declaration*, never a permission.
   - **Scripts over 131,072 characters (128 KiB) fail validation** with a `syntax` error
     before they are parsed. The limit is a crash guard for CPython 3.10's parser, not a
     style rule; split a script that large into smaller ones. The spec byte budget
     (256 KiB) still applies on top.
3. **Run** — with an explicit, pre-announced `--run-id` so it can be cancelled.
   **Workflows are NEVER auto-run by an agent.** The user approves each run.
4. **Status / cancel / resume** — `cao workflow status <run-id>`,
   `cao workflow cancel <run-id>`, `cao workflow resume <run-id>`.

A validation that reports `valid` (status `pass` or `pass_reserved`) exits 0; a failing
spec exits 1 and lists each error. A YAML file in an older format (status
`upgrade_required`) also exits 1, with a line that says it needs an upgrade.

## Parameterized workflows (inputs)

Instead of editing a constant per run, declare inputs once and pass values at invocation
time — this is what makes a workflow reusable as a **tool**: author once, invoke with
different inputs.

A workflow declares a **module-level `INPUTS` dict** and reads the resolved values at
runtime with `get_inputs()`:

```python
# ./summarize.py — a draft; `cao workflow create` decides where the spec lands
from cao_workflow import run_step, emit_output, get_inputs

INPUTS = {
    "target_file": {"type": "path", "required": True},
    "max_points":  {"type": "int",  "required": False, "default": 3},
    "verbose":     {"type": "bool", "required": False, "default": False},
}

inputs = get_inputs()                      # {} when nothing was declared; never raises
target_file = inputs["target_file"]        # canonicalized absolute path
max_points = inputs.get("max_points", 3)

review = run_step(
    "claude_code", "reviewer",
    f"Summarize {target_file} in {max_points} bullet points. Return the summary only.",
)
emit_output({"summary": review.output})
```

Install the draft and run it with `--input key=value` (repeatable):

```bash
cao workflow create summarize --from-file ./summarize.py
cao workflow run summarize --run-id sum-1 \
  --input target_file=/abs/path/to/report.md \
  --input max_points=5 \
  --input verbose=true
```

Each `INPUTS` entry declares a `type` (`string` | `int` | `bool` | `path`), whether it
is `required`, and an optional `default`. At run start, before any step or terminal is
created, values are **validated against the declaration** — an undeclared key, a
wrong-typed value, or a missing required input is a clear error (400) and nothing runs.
`path`-typed inputs are canonicalized through CAO's shared path validator (realpath +
blocked-dir rejection). The resolved map is **capped at 32 KiB** and is **journaled and
replayed verbatim on resume**, so a resumed run sees byte-identical inputs (deterministic).

The CLI sends every `--input` value as a raw string. The server converts a string for
`int` inputs (a base-10 integer, with an optional sign) and `bool` inputs (`true`/`false`,
in any case), from any client, and ignores surrounding whitespace. It keeps the text
unchanged for `string` inputs, so `02139` keeps its leading zero. The
engine then validates the value against the declared type, so a mismatch surfaces as
an error rather than running with the wrong value. An older `cao-server` does not convert
strings, so restart the server after upgrading the CLI; otherwise `int` and `bool`
inputs fail with `must be an int` or `must be a bool`.

## YAML step fields: `call` and `params`

A YAML step can carry two optional fields, `call` and `params`.

```yaml
version: 2
name: order-sync-check
description: Order sync smoke check
mode: sequential
inputs:
  run_label: {type: string, required: true}
steps:
  - id: check-ddb-row
    provider: claude_code
    agent: ddb-checker
    call: handoff
    params:
      aws-profile-name: "beta"
      table-name: "example-table"
    prompt: "Check that the order row for {{workflow.inputs.run_label}} exists. Reply PASS or FAIL."
    next:
```

`call` says how the engine hands the step to its agent. The value is `handoff`, `assign` or
`send_message`, and a step without `call` is a `handoff`. Only `handoff` runs in this build.
`assign` and `send_message` are reserved:

- validation reports `pass_reserved`, with a note such as
  `construct 'assign' is reserved (not built yet)`;
- a run that uses one is refused with `501` on both `POST /workflows/runs` and
  `POST /workflows/runs:submit`, before anything is journaled.

The loop fields (`until`, `max_iterations`, `on_stall` and `on_no_progress`) are reserved the
same way. Validation reports `pass_reserved`, and a run that sets one is refused with `501`
on both run routes, before anything is journaled. Resume refuses a run whose journaled spec
sets one, with `501` too, because a run journaled before this refusal existed can carry one.

`params` is a map of names to string values that the step's agent needs, such as a profile
name or a table name. The grammar check enforces these rules:

- at most 32 entries per step;
- each name starts with a letter and has at most 64 characters, using letters, digits,
  `_`, `.` and `-`;
- each value is a string of at most 512 characters, on one line, with no `{{...}}`
  placeholder.

Quote numbers and booleans (`"123456789012"`, `"true"`). An unquoted value parses as a
number or a boolean, and validation fails with a message that names the step and the param.

The engine adds the params to the end of the step prompt, in the order they are declared:

```text
Check that the order row for run-7 exists. Reply PASS or FAIL.

Parameters for this step:
- aws-profile-name: beta
- table-name: example-table
```

Values are sent as written. A value that contains a `{{...}}` placeholder fails the grammar
check, because param values are fixed when the workflow is built:

```text
step 'check-ddb-row': param 'table-name' contains a {{...}} placeholder. Param values are fixed when the workflow is built.
```

Single braces, as in a JSON value like `{"a": 1}`, are allowed. The grammar check runs at
save, validate and run, so such a value fails at each of them. A step with no params and no
`output_schema` gets exactly the prompt it got before params existed. A step with an
`output_schema` also gets the `workflow_return` instruction and its schema in its first
prompt. Retries, the structured-output reprompt and `cao workflow step` replays send the same
parameters block.

**Params are journaled in plaintext**, with the rest of the spec in the run's snapshot, the
same as inputs. Never put a secret in a param. Pass the name of a profile or a secret, and
resolve the value inside the step.

### Params a profile declares

An agent profile can declare the params a step that uses it must fill (see
[Workflow step params](agent-profile.md#workflow-step-params)). When it does, the server
checks each step's values against the declaration:

- a required param is set and not empty (an empty string counts as missing);
- an `int` value is a whole number of at most 18 digits, such as `"25"` or `"-3"`;
- a `bool` value is exactly `"true"` or `"false"`;
- a value for a param with an `enum` is one of the enum values, written as a string.

Step values stay quoted strings. A step may also set params the profile does not declare.
The errors name the step and the param, and never the value:

```text
step 'read-orders': missing required param 'table_name' (declared by profile 'dynamodb-query-agent')
step 'read-orders': param 'limit' must be a whole number
step 'read-orders': param 'partition_key_type' must be one of: S, N, B
```

The check runs in two places:

- **Validate.** `cao workflow validate` and `POST /workflows/validate`, in both its path
  form and its source form, run it after the grammar check passes. Each error is added to
  `errors`, and the result is `fail`.
- **Run start.** `POST /workflows/runs` and `POST /workflows/runs:submit` refuse the run
  with `422`, with the errors in `detail`, before anything is journaled. `cao workflow run`
  prints the errors and exits 1.

It does not run when a workflow is saved, so a workflow can be saved on a machine where its
profile is not installed. It does not run on resume or replay, which use the run's journaled
spec. A profile that is not installed, or that fails to load, gives no errors here; the
step's launch reports it, as before.

Nothing is filled in at run start. A run sends exactly the values in the file. A declared
default reaches a step only when the workflow builder wrote it into the file, so a later
change to the profile's default cannot change what a saved workflow sends.

## YAML step field: `when`

A YAML step can run only when an earlier step's answer matches a value. The step names one
field of that answer, an operator and a value:

```yaml
version: 2
name: nightly-check
steps:
  - id: check
    provider: claude_code
    agent: dlq-checker
    prompt: Check the DLQ and give a verdict.
    output_schema:
      type: object
      properties:
        verdict: {type: string, enum: [pass, fail]}
      required: [verdict]
    next: report
  - id: report
    provider: claude_code
    agent: report-writer
    when: "steps.check.output.verdict == 'pass'"
    prompt: Write the nightly report.
    next: escalate
  - id: escalate
    provider: claude_code
    agent: escalator
    when: "steps.check.output.verdict == 'fail'"
    prompt: "Escalate the DLQ check. Verdict: {{steps.check.output.verdict}}"
    next:
```

A skipped step still passes the run on through its `next`, so `escalate` is reached whether
`report` ran or not. To route the run instead of guarding each step, use a `next` decision
(see [Spec format versions](#spec-format-versions)).

`when` holds exactly one comparison: `steps.<id>.output.<field>`, an operator, and a value.

| Operator | Holds when the field | Value |
|---|---|---|
| `==` | equals the value exactly | a quoted string, a whole number, `true` or `false` |
| `!=` | does not equal the value | the same |
| `>` | is a whole number greater than the value | a whole number, on an `integer` field |
| `>=` | is at least the value | the same |
| `<` | is a whole number less than the value | the same |
| `<=` | is at most the value | the same |
| `contains` | holds the text, ignoring case | a quoted, non-empty string |
| `!contains` | does not hold the text, ignoring case | the same |

`contains` is for a field the agent fills with its own words, such as
`steps.collect.output.response contains 'stuck'`. An exact `==` on free text rarely holds,
because an agent seldom writes the same words twice. The four number comparisons work on an
`integer` field, so `steps.count.output.n > 1` runs the step when the count is above 1. A
word operator needs a space on each side. Nothing else parses: there is no `and` or `or`,
and the text is never evaluated as code. A two-sided range such as `1 < n < 10` is two
decision cases, not one comparison. Two steps with opposite conditions make a two-way
branch. For anything bigger, write a Python workflow.

The grammar check rejects a condition, with a message that names the step, when:

- it does not parse;
- it names a step that is not earlier in the list;
- the named step's `output_schema` does not list the field under both `properties` and
  `required`;
- the field does not declare one type: `string`, `integer` or `boolean`;
- for `==` and `!=`, the value has a different type, or is not one of the field's `enum`
  values;
- for `>`, `>=`, `<` and `<=`, the field is not an `integer`, or the value is not a whole
  number;
- for `contains` and `!contains`, the field is not a string, the value is not a quoted
  non-empty string, or none of the field's `enum` values holds it.

```text
step 'report': when compares steps.check.output.verdict with 'passed', which is not one of its enum values ("pass", "fail")
```

The engine decides each condition when the run reaches the step, before the step starts:

- **The named step completed.** The engine checks its answer against that step's
  `output_schema`, then compares the field with the value.
  For `==` and `!=` the types must match, so `1` never equals `true` and `"1"` never equals
  `1`. If the comparison holds, the step runs as usual. If not, the step is skipped.
- **The named step was skipped** by its own condition. The comparison is false, so this step
  is skipped too, and a branch can follow a branch.
- **The named step has no validated answer.** It failed under `on_failure: continue`, it
  settled `completed_unvalidated`, or its answer does not match its `output_schema`. The
  decision cannot be made, so the step fails with error kind `condition`, without an
  attempt, and its own `on_failure` applies.

A step with an `output_schema` returns its answer through the `workflow_return` tool. The
engine ends that step's prompt with an instruction to do so, with the schema, so the
answer can arrive on the first attempt.

The step's agent must be able to call `workflow_return`. CAO's own tool gate always lets it
through, but Kiro CLI gives an agent only the tools in its installed `tools` list. `cao
install` adds `workflow_return` to that list for any profile that declares `cao-mcp-server`
(see [Provider Enforcement](tool-restrictions.md#provider-enforcement)), so keep that server
under `mcpServers`, and reinstall a Kiro agent installed before this. Without the tool, the
answer never reaches the run: the step settles `completed_unvalidated` after its reprompt,
and a step whose `when` reads it fails with error kind `condition`.

A step skipped by its condition never starts: it has no terminal and no attempt. Its
`step.skipped` event carries the reason `condition_false` and no answer text. The condition
itself is in the run's spec snapshot.

A prompt can use an earlier step's answer with `{{steps.<id>.output.<field>}}`. When that
step was skipped, it has no answer and the prompt cannot be built, so the step that uses
it is skipped too, with the reason `upstream_skipped`. This holds whether or not that step
has a `when` of its own, and the skip passes on to any later step that uses its answer.
To run a step on every path, give it a prompt that uses only steps that always run.

A run whose steps all completed or were skipped this way ends `completed`.

**Resume** keeps the completed steps and their answers, and re-runs every other step,
skipped ones included. Each condition is evaluated again against the same answers, so it
gives the same result. There is one exception. A step can fail on its `when` or a `next`
case because the answer it reads cannot be used: it was never validated, it lacks
the field, or it does not match its step's `output_schema`. That answer would stop the step
the same way on every resume. So resume runs the step that gave the answer again, with its
side effects. It also runs again every kept step whose prompt or `when` used that answer,
directly or through another such step. Only the comparison that stopped the step counts,
so a step the run never reached, or a later case of the same decision, causes no rerun. [Re-running one step](#re-running-one-step) with
`cao workflow step` runs a conditional step whatever its condition says, and never changes
the run.

## Spec format versions

A YAML workflow declares its format with a top-level `version:`. This CAO reads format 2.
A file with no `version` is format 1, the format before `next` existed.

### `next`: where the run goes after a step

In format 2 every step has a `next`. There is no default. Its value is one of:

- a step id lower in the list: the run goes to that step;
- empty (`next:` with nothing after it): the run ends after this step;
- a list of cases, which makes the step a decision.

A decision takes the first case whose `when` holds. If none holds, it takes the `else`
case. An empty `to:` or `else:` ends the run.

A list with no `else` is allowed only when it always finds a path. Its cases must all use
`==` on one field and cover every value of that field: a boolean, or a field with an
`enum`. The decision also needs an answer to read. So a list with no `else` is refused when
a case reads a step that can be skipped, or when the deciding step itself can be skipped. A
step can be skipped when it has a `when`, or when its prompt uses the answer of a step that
can be skipped. The message names both steps:

```text
step 'decide': its next needs an else, because step 'report' can be skipped
```

A case that reads a skipped step is false, so with an `else` the run takes the `else`.

```yaml
version: 2
name: order-check
steps:
  - id: classify
    provider: claude_code
    agent: classifier
    prompt: Classify the order as A or B.
    output_schema:
      type: object
      properties:
        path: {type: string, enum: [A, B]}
      required: [path]
    next:
      - when: "steps.classify.output.path == 'A'"
        to: handle-a
      - when: "steps.classify.output.path == 'B'"
        to: handle-b
  - id: handle-a
    provider: claude_code
    agent: worker
    prompt: Handle path A.
    next:
  - id: handle-b
    provider: claude_code
    agent: worker
    prompt: Handle path B.
    next:
```

A `next` target must be a step lower in the list, so the list stays a valid run order and a
`next` can never loop. Every step must be reachable, and a step reads only the answers of
steps on every path to it. A step whose `next` is a decision cannot also carry a `when` or
use `on_failure: continue`, since either would let the run reach the decision with no answer
to decide on. A step the run routes around is skipped with the reason `not_on_path`.

### Running an older workflow

A format 1 file is refused at run start with `409` and a message to upgrade it. Upgrade it
with the Upgrade button on the Workflows page, `cao workflow upgrade <name>`, or
`cao workflow upgrade --all` for every one that needs it. The upgrade adds `version: 2` and
a `next` to each step, the last one empty. It keeps every key format 2 knows. It removes
the keys format 1 ignored and lists them: keys CAO did not know, and a step's `when`,
which format 1 never ran. So the workflow runs the same steps in the same order. Comments
are not kept, because CAO rewrites the file. A run that started before the upgrade still
resumes: its saved copy is upgraded in memory the same way, and the journal is left as it
was.

A file whose `version` is newer than this CAO is refused with a message to upgrade CAO.
CAO versions before this release do not know `version` or `next`. They ignore both, and
`when` too, so they run a format 2 file top to bottom, every branch included. Do not run a
format 2 file on an older CAO.

## Running: submit-and-follow, detach, or block

`cao workflow run` **submits the run asynchronously and then follows it** — it prints the
run id as soon as the run is durably recorded, then polls until the run reaches a terminal
state, exiting 0 on `completed` and 1 on `failed`/`cancelled`. A script run that stops at a
[gate](workflow-scripts-authoring-guide.md#stopping-for-a-person-with-gate) ends as
`awaiting_approval`, which exits 0 too, so read the state before you act on the result. Because the id is printed
before the run finishes, the run is addressable (`status`, `wait`, `result`, `cancel`) for
its whole life.

Update the `cao` command and the MCP server together with `cao-server`: an older client does not
know `awaiting_approval` and keeps polling a run that waits at a gate. An older `cao-server` cannot
read or resume such a run, so finish or cancel it before you go back to an older version.

Asynchronous submissions can wait for background-drive capacity: the concurrent background-drive
limit is fixed at 12 (`WORKFLOW_MAX_CONCURRENT_BACKGROUND_DRIVES`). While waiting, a run reports
`running` even though it has not started executing. If a competing script resume still holds its
claim after 30 seconds, the waiting drive releases its capacity without marking the run failed.
If that resume later fails, the run stays `running` without executing; cancel or resume it to recover.

Three shapes:

| Invocation | Behavior |
| --- | --- |
| `cao workflow run <name>` | Submit, print the id, follow to terminal. **Ctrl-C detaches** — it never cancels; the run keeps going server-side. |
| `cao workflow run <name> --detach` | Submit, print the id, exit 0 immediately without following. |
| `cao workflow run <name> --wait` | The retained fully-blocking path: hold the socket until the run finishes. |

> **Breaking change (issue #505) — `--json` output shape.** `run --json` previously echoed
> the complete `WorkflowRunResult` (`run_id`, `workflow_name`, `state`, `steps[]`,
> timestamps, `kind`). Because the default path now *follows* rather than blocks, it emits
> only the stable terminal object:
>
> ```json
> { "run_id": "hello-1", "state": "completed" }
> ```
>
> A non-TTY plain `run` (no `--json`) also emits this JSON, so a piped invocation has one
> stable machine format. **Scripts that read `steps[]` or `workflow_name` off `run --json`
> must change**: fetch the full result explicitly with `cao workflow result <id> --json`
> (or `cao workflow status <id> --json` for a mid-run snapshot). Exit codes are unchanged
> and identical across TTY, non-TTY, and `--json`.
>
> **`--wait --json` is the exception**: it still emits the complete `WorkflowRunResult`.
> `--wait` is the retained fully-blocking path, so returning everything in one call is the
> reason to reach for it. Only the default follow path and `--detach` emit the narrow
> `{run_id, state}` object.

So there are two machine shapes, chosen by invocation:

| Invocation | `--json` shape |
| --- | --- |
| `cao workflow run <name>` (default follow) | `{run_id, state}` |
| `cao workflow run <name> --detach` | the 202 body — `{run_id, state, links}` |
| `cao workflow run <name> --wait` | the full `WorkflowRunResult` |
| `cao workflow result <id>` | the full `WorkflowRunResult` |
| `cao workflow status <id>` | a mid-run snapshot |

Note that no run-level `output` field is returned by `result`, `status`, or the
`workflow_result` / `workflow_wait` MCP tools: run-level output is not journaled, so it is
only available from the blocking `run --wait` path. Per-step outputs are always present on
`steps[].output`.

Choose the shape by how the run is triggered, because the client-side ceilings differ:

- **`cao workflow run` (CLI)** follows by polling, so no single request has to survive the
  whole run. `--wait` uses a client socket timeout of **~8820s (~2.45h)**.
- **`workflow_run` MCP tool (from inside an agent session)** blocks, and is bounded by the
  **MCP host's own per-tool-call timeout** — a host-dependent limit (tens of seconds to a
  few minutes) that can **drop a long blocking call and lose its return value even though
  the server run keeps going**. For a long run from an agent, prefer submit + poll:
  `workflow_run` with a pre-announced id, then `workflow_status` / `workflow_wait`.

Always **pre-announce the run-id** before starting, so you (or the user) can
`cao workflow status <id>` and `cao workflow cancel <id>`.

## Watching a run

The web UI's run view shows each step's state, its final answer and its terminal. It reads
them from three places, which any client with read scope can read too.

**The final answer.** When a YAML step settles, it saves its final answer the way a script
step does: the step's last terminal message, with secrets redacted and capped at 32 KiB.
`GET /workflows/runs/{run_id}` returns it as `steps[].result`, an object with `text`,
`status`, `truncated` and `redacted`. A step that failed, or was cancelled while it ran,
saves an answer with empty `text`, and its state (`failed` or `skipped`) as `status`.
`result` is `null` for a step that has not settled, and for steps of runs from before this
change. A resume clears the saved answer of each step it runs again. The answer is kept in
the run journal regardless of `workflow_journal_capture_output`, like the rest of the step
row (see [Configuration](configuration.md#memory-memory)).

**The live screen.** A step's `terminal_id` is set as soon as its terminal exists, while
the step runs. `GET /workflows/runs/{run_id}/steps/{step_id}/screen` returns that terminal's
screen as plain text: the last 200 lines, redacted. Rows the terminal wrapped at its width
are joined first, so a secret that wraps is still redacted. herdr cannot join them, so on
herdr a secret split across lines is not redacted. It is a read-only capture. It never
attaches to the terminal, sends input or resizes the agent's window. It returns `410` once
the terminal has ended.

**The transcript.** When a step's terminal ends, CAO saves its scrollback, with wrapped
rows joined the same way. After that,
`GET /workflows/runs/{run_id}/steps/{step_id}/transcript` returns the last 256 KiB of it,
redacted. The cleanup service deletes it with the terminal's other logs after 14 days
(`RETENTION_DAYS`). The saved answer stays, because it is in the journal. A step that timed
out or crashed keeps its terminal open for inspection, so its screen stays readable and its
transcript appears only when that terminal is deleted.

**Event timing.** `terminal.created` is emitted as soon as the step's terminal exists,
before the step finishes. Each attempt that opens a terminal emits one, after
`step.attempt.started` and before the attempt's outcome (`step.completed`,
`step.attempt.failed`, `step.failed` or `step.skipped`). When a step's structured output is
missing or invalid, its one reprompt runs on a new terminal in the same attempt: the step's
`terminal_id` moves to that terminal, and a second `terminal.created`, with the same
attempt number, says so.

## Fan-out (concurrency)

To run steps concurrently, use a `concurrent.futures.ThreadPoolExecutor` and give
**every concurrent `run_step` an explicit, stable `step_id`**:

```python
import hashlib
import re
from concurrent.futures import ThreadPoolExecutor
from cao_workflow import run_step, emit_output, ShimError

def step_id_for(name):
    # [A-Za-z0-9_-], at most 64 chars; the digest keeps "a b" and "a.b" apart
    slug = re.sub(r"[^A-Za-z0-9_-]", "_", name)[:40]
    return f"summarize-{slug}-{hashlib.sha256(name.encode()).hexdigest()[:12]}"

def summarize(name):
    try:
        h = run_step("claude_code", "reviewer",
                     f"Summarize {name}. Return the summary only.",
                     step_id=step_id_for(name))     # STABLE, explicit step_id (required)
        return name, h.output
    except ShimError as exc:                          # per-unit tolerance
        return name, f"ERROR: {exc}"

items = sorted(some_items)                            # sorted() → stable item→step_id map
with ThreadPoolExecutor(max_workers=2) as pool:       # 2 is a good default for claude_code
    results = dict(pool.map(summarize, items))
emit_output(results)
```

Why these rules:

- **Explicit `step_id` is required for fan-out.** The default `call-N` counter is
  race-*free* but **not deterministic across runs** under concurrent scheduling — thread
  timing decides which call claims which `call-N`, so a resume would replay the wrong
  results and raise `ReplayDivergenceError`. `validate` warns when it sees executor use
  without a `step_id`; treat the warning as load-bearing.
- **`sorted()` your inputs** so the item→`step_id` mapping is stable across runs.
- **A `step_id` is 1-64 characters from `[A-Za-z0-9_-]`.** `validate` checks the literal
  text of an f-string id, so every value formatted into it must obey the rule too. Item
  names such as file names usually don't, hence the slug plus digest above. Don't key on
  the list index: if the inputs change between a halt and a resume, the same id points at a
  different item and replays the wrong stored result.
- **`max_workers=2` is a sensible default for `claude_code`** (measured: higher values
  starved the heaviest step). Tune it — expose it as an input — when steps are light.

See [`docs/examples/fanout_example.py`](examples/fanout_example.py) for the pattern
end-to-end.

## Operational tips

- **Secrets are references, never literal inputs.** Inputs are journaled in plaintext and
  replayed on resume. Pass a *name* (env-var name, secret id) and resolve the actual
  secret inside the step, not as a `--input`.
- **Match the step to the agent's capability.** A **read-only role** (e.g. `reviewer`)
  told to *write* a file will hang the full step budget waiting on a permission it can't
  get. Read-only steps must READ their inputs and RETURN findings inline. Only
  write-capable roles (e.g. `developer`) should be told to write files.
- **Write big outputs to files, return the path.** Don't return megabytes inline — have
  the step write to disk and return the path.
- **Prefer a headless provider (`claude_code`).** `kiro_cli` currently hangs on an
  interactive prompt from a workflow step (a fix is planned); until it lands, use a
  headless provider.

## Resume

`cao workflow resume <run-id>` re-drives an interrupted run. Your script never checks "am I
resuming?" — it **re-executes from the top**, every time, and the server decides each step
call as it arrives. Each step lands on one of three outcomes:

| Outcome | What happens |
| --- | --- |
| **replayed** | the stored result is returned and **nothing runs**. `StepHandle.replayed` is `True` |
| **executed** | the step runs again for real |
| **halted** | CAO will not decide this one alone: the run stops at that step and waits for a human |

A fourth outcome ends the run rather than one step: if the script changed at a step's key,
that step **diverges** and the run fails with `ReplayDivergenceError`. A **deterministic**
script (see Validate) resumes cleanly with no code change; a nondeterministic one diverges.

> **`replayed` qualifies `terminal_id`.** A replayed step's handle carries the ORIGINAL
> `terminal_id`, and that terminal **no longer exists**. `replayed` is the only thing that
> stops you reading, writing to, or waiting on a dead id — check it before you touch
> `terminal_id`. A replayed `terminal_id` is `None` when the stored attempt failed before
> its terminal existed.

Which steps can replay is decided from the step's *execution-affecting* inputs — the
provider, the agent profile name, the prompt, and the other fields that determine what
actually runs. Change one of them at the same step key and the step diverges rather than
replaying. That is why the determinism rules above are load-bearing.

> **A resume checks that it is still the same working directory before it re-drives anything.**
> While approval enforcement is on, a resume compares the run's working-directory root against the
> identity recorded when the run was admitted, and refuses with `409 plan_inputs_changed` if the
> directory at that path is no longer the one that was approved — or can no longer be read. This
> happens at resume **admission**, before the generation bump and before any recovery decision is
> written, so a refused resume changes nothing and leaves any still-live process for that run alone.
> The check covers both root kinds; see
> [Plan approval](#plan-approval-script-tier) for what the identity is and what it cannot catch.
> A resume is otherwise unaffected: a run whose directory never moved resumes exactly as before, and
> a run admitted before this check existed carries no recorded identity and is resumed without it.

### Halts and `--decide`

A step halts when its outcome is genuinely unknown or unverifiable: it was dispatched and
never settled and no declared recovery policy permits re-execution; its stored result is
unreadable; its recorded provenance cannot be verified under the current scheme; or its
author declared `recovery="manual"` and asked to see it. Inside the script the halt arrives
as a `409` — a `ShimHTTPError` whose body names `kind: "decision_required"`, the `step_id`,
and which condition fired; `str(exc)` now shows `(decision_required)` and the message too.

Resolve it by naming a decision per halted step and resuming again:

```bash
cao workflow resume <run-id> --decide <step_id>=rerun   # re-execute that step
cao workflow resume <run-id> --decide <step_id>=skip    # accept its stored result
```

`--decide` is repeatable — one per halted step. Over MCP, `workflow_resume` takes the same
thing as a `decisions` map, `{step_id: "rerun"|"skip"}`.

> **A decision authorises exactly ONE attempt.** If that attempt crashes before it settles,
> the next resume asks again rather than re-executing on the old consent. **Consent does not
> persist across resumes** — one `rerun` is never standing authorisation for a later one.

Whether re-running a step is acceptable at all is something *you* declare with `step()`'s
`recovery=` keyword. CAO cannot verify such a claim and does not try: a recovery policy
declares what re-running the step would mean, and never grants permission to do it. See
[the authoring guide](workflow-scripts-authoring-guide.md) before declaring one.

Two warnings for the blanket `except ShimError` in the fan-out pattern above: `ShimHTTPError`
is a `ShimError`, so a catch-all absorbs a halt or a divergence and lets the run finish with
a sentinel where a human decision was required. Re-raise when `.status == 409`.

## Re-running one step

`cao workflow step <run-id> <step-id>` re-executes **one** step of a recorded run — usually
one that already finished (or failed) — without re-running the workflow. Authoring a long
workflow used to
mean a full re-run per prompt edit — fixing two sentences in step 55 of 57 cost reaching
step 55 again. This verb closes that loop:

```bash
# re-run step 55 exactly as recorded
cao workflow step run-abc123 draft-summary

# re-run it with an edited prompt (from a file, or inline)
cao workflow step run-abc123 draft-summary --prompt-file /tmp/better-prompt.md
cao workflow step run-abc123 draft-summary --prompt-override 'Be terse. {{steps.research.output.notes}}'
```

The step's prompt is resolved from the **recorded** run — its journaled inputs and its
predecessors' outputs — so a step that templates off earlier steps runs with the same
values it saw originally. A replacement prompt replaces the *template*: `{{...}}`
references inside it still resolve against that run, which is what makes an edited prompt
runnable in place.

The source run is **never modified**: no journal row is written, no event is emitted, and
the recorded step's own output stays readable. Replay as many times as it takes. The
resolved prompt is printed alongside the output, because a wrong-looking output is usually
a prompt that resolved differently than expected.

A **still-running** run is fair game too, deliberately: the same immutability is what makes
it safe, so you can iterate on step 12's prompt while the run is still grinding through
step 30. Concurrent replays — of the same step, even — are independent; each one gets its
own private slot for structured output.

Limits: YAML-tier runs only (a script-tier step's inputs come from the script, not from a
spec snapshot), and a step whose predecessor never produced output cannot be replayed —
that fails with the missing reference named rather than running with a blank. An empty
`--prompt-override` (or an empty `--prompt-file`) is rejected rather than run: omit the flag
to reuse the recorded prompt. A replay is not cancellable — one watched step runs to the
step timeout. Exit code is 0 when the step ran, 1 when it failed.

Replays are deliberately absent from the journal and the event stream, which is what keeps
them non-destructive — so they are also invisible to anything reading those as an execution
audit log. Each one is logged at INFO by the server; that is the trail.

## CLI reference

All seventeen verbs live under `cao workflow`.

| Verb | Flags | Description |
| --- | --- | --- |
| `validate <file>` | `--json` | Validate an installed spec without running it. The path is resolved against the workflows directory. Exit 0 valid, 1 invalid. Exit 1 for a file that needs an upgrade too. Use `create` or `update` to validate and install a draft. |
| `create <name>` | `--from-file <path>` (required), `--json` | Create a **new** Python spec named `<name>` from a source file. Refuses to overwrite an existing spec — use `update`. Python only; a YAML-tier name is refused with a message naming the restriction. The source is sent as text and the **server** decides where it lands (validation, lint gate, path containment, atomic write, index update all happen server-side). Prints the new `content_hash`, which is what `update` wants next. Exit 0 created, 1 refused/errored. |
| `update <name>` | `--from-file <path>` (required), `--expected-hash <hash>` (required), `--json` | Replace an **existing** spec's source, refusing a stale update. Refuses to create — use `create`. `--expected-hash` is required and is never computed for you: it is your assertion about what you believe you are replacing, and a hash derived from the file about to be overwritten would always match. There is no `--force`. Get the current hash from `get <name>` (the `Hash:` line). |
| `list` | `--dir <path>`, `--json` | List indexed workflows (rebuilt from spec files on disk). Script-tier rows show `-` for step count. |
| `get <name>` | `--json` | Show the parsed/validated spec for a name or file path. |
| `delete <name>` | `--yes` / `-y`, `--json` | Delete a workflow's spec file and index row (prompts unless `--yes`). |
| `upgrade <name>` | `--all`, `--yes` / `-y`, `--json` | Upgrade a YAML workflow stored in the workflows directory to the current spec format. Shows the diff, then writes after a prompt unless `--yes`. `--json` does not prompt, so it needs `--yes`, and lists each target's `removed_keys` and `has_comments`. `--all` upgrades every stored workflow that needs it: a failure does not stop the others, every result is printed, and the command exits 1 if any failed. See [Spec format versions](#spec-format-versions) below. |
| `run <name_or_path>` | `--input k=v` (repeatable), `--run-id <id>`, `--working-directory <path>`, `--detach`, `--wait`, `--json` | Submit a run and follow it to a terminal state. `--detach` submits and exits; `--wait` blocks inline. Exit 0 completed or awaiting approval, 1 failed/cancelled. `--json` emits `{run_id, state}` — see the breaking-change note above. |
| `status <run_id>` | `--json` | Point-in-time status snapshot for a run (full detail, including steps). |
| `runs` | `--state <state>`, `--limit <n>`, `--json` | List recorded runs from the durable journal, newest first. |
| `wait <run_id>` | `--timeout <seconds>`, `--json` | Follow an already-submitted run by polling until terminal. Same exit codes as `run`. `--timeout` stops the wait, not the run, after about that many whole seconds (1 to 1000000000; no limit by default): it prints the last known state, and the connection error if the last poll failed, to stderr and exits 124. The limit is approximate, because the connection and each read of a request have separate timeouts, so one slow request can run past it. With `--json`, a timeout emits `{run_id, state, timed_out}` with `timed_out: true`; `state` is `null` if no poll succeeded. |
| `result <run_id>` | `--json` | The complete `WorkflowRunResult` for a run — the full-detail surface `run --json` no longer prints. Answers for an **in-flight** run too (the steps settled so far), not only a finished one, and works for a detached or post-restart run because it is assembled from the journal. |
| `events <run_id>` | `--follow/--no-follow`, `--after-seq <n>`, `--json` | Stream live per-run ordered progress (SSE). `--no-follow` does a one-shot batch read. Requires the events route from issue #504 — on a build without it, both modes report that the stream is unavailable and point at `wait`/`status`, rather than claiming the run is unknown. |
| `resume <run_id>` | `--decide STEP_ID=rerun\|skip` (repeatable), `--json` | Resume a crashed/failed run, or one that waits at a gate, from its journal (blocks). Each step is replayed, executed, or halted. `--decide` resolves a halted step and authorises **exactly one attempt** — see Halts and `--decide` above. |
| `step <run_id> <step_id>` | `--prompt-file <path>`, `--prompt-override <text>`, `--json` | Re-execute ONE recorded step live (blocks), resolving its prompt from the recorded run. Leaves the run untouched. The two prompt flags are mutually exclusive. YAML tier only. Exit 0 ran, 1 failed. |
| `cancel <run_id>` | — | Cooperatively cancel a running workflow, or a run that waits at a gate. A script run cancelled while waiting for background-drive capacity (reported as `running`) never starts its process; it can still be resumed. |
| `approve <plan_id>` | `--json` | Approve a plan identifier so runs of that plan may start. Idempotent — a repeat reports the original approver and timestamp rather than overwriting them. **There is no revoke.** Requires the `cao:admin` scope when auth is enabled. Exit 0 approved (whether newly or already), 1 rejected/unreachable. See [Plan approval](#plan-approval-script-tier) below. |

## MCP tool reference (from inside an agent session)

Fifteen workflow tools are exposed over MCP. Each returns a structured `{ok, ...}` envelope on
every path and never raises into the agent loop.

| Tool | Description |
| --- | --- |
| `workflow_create` | Create a **new** Python spec from source **text** (not a path). Thin client over `POST /workflows`; refuses to overwrite an existing spec. |
| `workflow_update` | Replace an existing spec's source, refusing a stale update. Requires `expected_hash` — the hash you believe the spec currently has. |
| `workflow_get` | Read a spec back, including its source and `content_hash`. FR-10's "inspect" operation: what the workflow currently **is**, not what you last sent. |
| `workflow_validate` | Lint spec source **without creating anything**. Takes text, so a draft can be checked before it exists anywhere — validate, revise, then create. |
| `workflow_run` | Run a workflow to completion **inline** (blocking). Bounded by the MCP host's per-tool-call timeout — see the ceiling note above. |
| `workflow_start` | Submit a run **asynchronously**; returns the run id immediately without waiting. |
| `workflow_status` | Point-in-time status snapshot for one run. |
| `workflow_wait` | Poll a submitted run to a terminal state, then return `{ok, run_id, state, kind, steps}`. |
| `workflow_result` | The complete retained result for a run; answerable for a detached or post-restart run. |
| `workflow_list` | List recorded **runs** from the durable journal (not specs). |
| `workflow_events` | Read live per-run ordered progress. Needs the events route from issue #504. |
| `workflow_resume` | Resume a crashed/failed run, or one that waits at a gate, from its journal. Each step is replayed, executed, or halted; a `decisions` map (`{step_id: "rerun"\|"skip"}`) resolves a halted step and authorises **exactly one attempt**. |
| `workflow_cancel` | Cooperatively cancel a running workflow, or a run that waits at a gate. A script run cancelled while waiting for background-drive capacity (reported as `running`) never starts its process; it can still be resumed. |
| `workflow_return` | Called by a worker to hand its structured step output back to the run. |
| `workflow_plan_approval` | **Read-only.** Report a run's plan identifier and whether that plan is approved. There is deliberately **no MCP tool that grants an approval** — see the asymmetry note below. |

### CLI ↔ MCP name mapping

The two surfaces grew separately and their names do **not** line up. Read this table
before assuming a verb and a tool with similar names do the same thing:

| Concept | CLI verb | MCP tool |
| --- | --- | --- |
| Create a spec | `create --from-file <path>` | `workflow_create` (source **text**) |
| Update a spec | `update --from-file <path> --expected-hash` | `workflow_update` (source **text**) |
| Read a spec | `get <name>` | `workflow_get` |
| Validate | `validate <file>` (installed spec) | `workflow_validate` (source **text**, including drafts) |
| List workflow **specs** | `list` | *(none — MCP has no spec-listing tool)* |
| List workflow **runs** | `runs` | `workflow_list` |
| Submit asynchronously | `run` (the default) | `workflow_start` |
| Run inline / blocking | `run --wait` | `workflow_run` |
| **Grant** a plan approval | `approve <plan_id>` | *(none — deliberately)* |
| **Report** a plan's approval | *(none)* | `workflow_plan_approval` |

> **The four authoring pairs line up by name but not by input.** `create` and `update` take a
> **draft file path** on the CLI, while `validate` takes a path to a spec already in the workflows
> directory; all three take **source text** over MCP. That is deliberate — an agent holds a draft in
> context and has nowhere to put a file, whereas a person already has one on disk — but it means the
> CLI flag and the tool argument are not interchangeable. In both directions the server does the
> validating, containment-checking and writing; neither surface writes to the spec directory itself.
>
> **`list` and `workflow_list` are false friends.** The CLI's `list` lists **specs**; the
> MCP `workflow_list` lists **runs**. An agent reaching for "the list tool" expecting specs
> gets runs. The CLI equivalent of `workflow_list` is `cao workflow runs`.
>
> `run` and `workflow_run` are also not equivalent: the CLI's bare `run` submits
> asynchronously and follows, whereas the MCP `workflow_run` blocks inline. The MCP
> counterpart of the CLI default is `workflow_start`.
>
> **Approval is asymmetric on purpose, not by omission.** The CLI can grant an approval and MCP
> cannot; MCP can report one and the CLI has no dedicated verb for that (`cao workflow approve`
> reports the existing record when it finds one). An MCP grant tool would let an agent approve the
> plan it just wrote, which is precisely what the approval gate exists to prevent. An agent that meets
> a refusal should call `workflow_plan_approval` and ask the human to run `cao workflow approve`.

## Plan approval (script tier)

A script plan needs human approval before it can run: an operator approves it
with `cao workflow approve <plan_id>` using the exact identifier from the `403`
refusal, then runs it again. The first run of a new or changed script plan is
refused by design. An agent must present the identifier to the user and stop;
there is no agent-side tool that grants approval.

**Nothing in this section applies to YAML workflows.** Script-tier approval enforcement is active by
default.

For a working directory inside a Git repository, the plan identifier records the commit and the uncommitted and untracked files of the whole repository, also when the run starts in a subdirectory.

For a working directory outside any Git repository, the plan identifier records the directory's canonical path and the filesystem's own identity for that directory (its device and inode), and nothing about its contents.

A script-tier run freezes an **execution manifest** at run start — the workflow's source hash, its
resolved inputs, the repository/worktree baseline, and a digest of the installed agent profile set —
and derives a **plan identifier** (`plan_id`, of the form `plan-v2:<digest>`) from the
execution-affecting fields. Change any of them and the `plan_id` changes, which is the mechanism by
which a changed plan needs its own approval. What the manifest actually persists is the resulting
opaque `plan_id`, not the profile-set digest itself — the digest is computed, folded into `plan_id`,
and discarded; it is never written to the manifest as its own value.

> **The agent profile set is part of plan identity, and the whole set is.** A step's behaviour and tool
> policy come from whichever agent profile it names, resolved from a file outside the script at launch
> time, so editing a profile changes how an approved plan executes. Script-tier steps are discovered by
> executing the Python, so at approval time there is no list of which profiles a run will name — the
> digest therefore covers **every installed profile**, not just the ones a script happens to use. The
> practical consequence: `cao install <anything>`, or editing any profile in your agent store or any
> file `cao install` wrote for a profile (the Kiro agent JSON, the Copilot or OpenCode agent file, the
> shared OpenCode `opencode.json`, the installed context copy), invalidates every existing approval and
> the next run of each plan is refused until re-approved. The packaged built-in profiles are in the set
> too, so a CAO upgrade that changes a bundled profile also moves every `plan_id`.

> **A working directory outside Git is bound by its identity, not by its path.** A path is not an
> identity: a directory moved away and replaced by a different directory at the same path keeps the
> path. So for a non-Git root the identifier records the directory's device and inode (`st_dev`,
> `st_ino`) alongside its canonical path, and the launch guard re-checks the pair at every agent launch
> in the run. Move the directory away and put a different directory at the path — or mount a different
> filesystem there — and the next run gets a new `plan_id` and is refused until re-approved; do it
> while a run is in flight and that run's next agent step is refused with `plan_inputs_changed`, and so
> is a **resume** of it. What this does **not** catch is a directory **deleted and created again** at
> the same path: ext4 and XFS hand out the inode number that was just freed, so the recreated directory
> can get the same pair back and keep the approval. See
> [What an approval does not cover](#what-an-approval-does-not-cover).
>
> A **Git** root's `plan_id` is deliberately not bound this way — its identity is the commit plus the
> worktree digest, which is content rather than location, so a different directory at the same path
> already produces a different `plan_id` and two checkouts in the same state keep sharing one approval,
> on one machine or two.
>
> **The launch guard binds a Git root too, and that is not the same thing.** The argument above settles
> the case ACROSS runs only. Nothing recomputes `plan_id` inside a run or at a resume: a resume reuses
> the identifier already frozen on the run, and an agent launch compares only the per-run record. So
> `git worktree remove` followed by `git worktree add <same path> <other branch>` during a long step,
> or a re-clone at the path, would otherwise leave the script running in the old directory (its working
> directory keeps the old inode alive) while every later terminal is started **by path** inside the
> replacement checkout, under the original approval. The guard therefore records the same device and
> inode pair for either kind of root, taken from the same single `stat` the identifier used. That pair
> never reaches `plan_id`, so **no Git identifier moves and no existing Git approval is invalidated.**
>
> The pair identifies a directory on this machine, so a non-Git plan's identifier is machine-local by
> construction, and anything that renumbers the directory without changing it — a restore from backup,
> an `rsync` into a fresh directory, a remount that assigns a different device number — costs one
> re-approval. That is the price of the binding, and it is the direction to prefer: a spurious
> re-approval is a prompt, while a reused approval is a directory nobody reviewed. **For a run that is
> already in flight the cost can be the run**, not just one re-approval: some filesystems take their
> device number at mount time (NFS is one), so a reboot or a remount between a crash and a resume makes
> the recorded pair unmatchable. That resume is refused with `plan_inputs_changed` and the operator
> starts a new run, which is the fail-closed direction — the guard cannot distinguish "same directory,
> new device number" from "different directory".
>
> **Where the filesystem supplies no usable identity, CAO falls back and says so.** Some network
> mounts, container overlays and Windows volumes report no inode for a directory. CAO does not refuse
> those runs — that would make every script run on such a filesystem unapprovable — and it does not
> skip the binding silently either. The manifest records
> `repo_baseline.root_identity: {"bound": false, "reason": "root_identity_unsupported"}` (or
> `root_identity_unreadable` if the directory could not be read at all), the server logs a warning
> carrying that reason and no path, and the unbound marker is itself part of the `plan_id` — so a plan
> whose root identity could not be bound has a different identifier from one where it was, and you can
> see which you are approving. On such a filesystem the non-Git root falls back to path-only identity,
> which is what every non-Git root had before this change.

> **Migration: new runs move to `plan-v2`; approved `plan-v1` resumes still pass.** A `plan_id` computed after
> upgrading always uses the new `plan-v2:` scheme, so the first NEW run of every plan is refused until
> re-approved under its `plan-v2:` identifier — a `plan-v1` approval attested to a plan whose agent
> profiles were never examined, so it cannot satisfy the new scheme. This does **not** reach a run that
> was already frozen and approved before the upgrade and left resumable: resume reuses that run's
> frozen `plan_id` verbatim rather than recomputing it, so an approved `plan-v1` resume still proceeds
> on its original approval. Its per-run launch guard record carries no scheme marker, so each of its
> agent launches is still checked under the rule it was admitted with (the profile text alone, without
> the installed files); new runs record `launch-guard-v2` and are checked under the full rule.
> Re-approve each plan once it is run fresh.
>
> The root-identity binding above does **not** bump the scheme — `plan-v2` names the field set, and the
> root identity is new content in an existing field rather than a new field. It does change the
> identifier of every plan whose working directory is outside Git, so those plans are refused once and
> re-approved under their new `plan-v2:` identifier. Plans in a Git working directory keep their
> existing identifiers. A run already admitted and left resumable keeps launching its steps: its
> `launch-guard-v2` record carries no root identity, and a record written before the binding existed is
> checked without it rather than refused.

### It is on by default

Approval enforcement is **on by default**.

> **This is a behaviour change, not a fix.** A script-tier plan that ran yesterday under no approval
> is refused today. If you run script-tier workflows non-interactively, approve each plan first with
> `cao workflow approve <plan_id>`, or opt out as shown below. YAML-tier workflows are unaffected.

Nothing is required to enable it. The environment variable still works and is now useful for
re-asserting the default rather than switching it on:

```bash
# the default -- the gate is already on
cao-server

# re-assert it explicitly (for example in a script whose settings.json you do not control)
CAO_WORKFLOW_REQUIRE_APPROVAL=1 cao-server

# invoke the CLI client normally
cao workflow run my-script
```

#### Opting out

Only the server's `settings.json` can turn the gate off:

```json
{
  "workflow": {
    "require_approval": false
  }
}
```

#### Recovering from malformed settings

With `CAO_WORKFLOW_REQUIRE_APPROVAL` unset, unreadable, undecodable, malformed JSON, or invalid
approval settings **fail closed**: the gate remains on. Repair `settings.json` and restart or reload
the CAO server. A valid explicit JSON boolean `workflow.require_approval: false` is the only
settings-file opt-out; `null`, strings, and numbers are invalid and do not disable enforcement.

#### What a refusal looks like

The refusal causes are deliberately distinct, because the operator's next action differs:

| Status | Meaning | What to do |
|---|---|---|
| `403` | The plan's `plan_id` has no approval. | `cao workflow approve <plan_id>`, then run again. |
| `409` | `plan_inputs_changed`: while approval enforcement is on, the run's recorded agent profile or memory setting changed, the directory at its working-directory path was replaced or removed, its launch state is unreadable, approval enforcement was turned on after this run started, or approval settings could not be read. This surfaces from an agent step's `POST /terminals/run-step`, not the initial run attempt. | Start a new run for changed inputs, a replaced working directory, unreadable launch state, or newly enabled enforcement. A working directory that was **removed** rather than replaced needs restoring first — starting a new run in a path that does not exist is refused with `422`. If approval settings could not be read, repair `settings.json`, then resume. |
| `502` | A script run's admission memory changed since admission, its memory manifest is unreadable, or its memory could not be re-resolved before the agent step created a terminal. The detail's `kind` is `error`, and no terminal was created. This surfaces from an agent step's `POST /terminals/run-step`. | Start a new run when the memory changed or the manifest is unreadable. A run with an unreadable manifest cannot pass this check again. With approval enforcement off, a run whose memory changed stays refused until its memory matches the admission digest again or memory is turned off. With enforcement on, it stays refused until its memory matches the admission digest again, and turning memory off makes the next agent step fail with `409 plan_inputs_changed` instead. A new run is the way to take the new memory. If the memory could not be re-resolved, run `cao workflow resume <run-id> --decide <step_id>=rerun` to retry the step; if it keeps failing, start a new run. |
| `503` | CAO could not compute a plan identifier: untracked files exceed 64 MiB or contain unsupported entries, Git is unavailable/unreadable/timed out, files changed during the snapshot, profiles are unreadable, the freeze failed, or an older run has no recorded identity. | Follow the message; retry only when it says the cause was transient. No approval will help. |
| `503` | The approval store could not be read, so CAO cannot determine whether the plan is approved. | Restore database access, then retry. The run remains refused. |

An operator may choose the settings-file [opt-out](#opting-out) as an explicit policy decision. An agent must follow the refusal message and must not disable approval enforcement.

The missing-approval and missing-identity refusal bodies carry the identifier as a **field**, not only in the message
(issue #583 Bolt 3), so a script or agent branches on it rather than parsing prose:

```json
{
  "detail": {
    "kind": "approval_required",
    "plan_id": "plan-v2:9f3c…",
    "message": "Plan 'plan-v2:9f3c…' has not been approved. …"
  }
}
```

`kind` is authoritative and the status mirrors it: `approval_required` → 403, and
`plan_identity_unavailable` → 503 with `plan_id: null`, because in that case there is no identifier to
approve. `cao workflow run` and the `workflow_run` tool both read that field and print — or return — the
exact `approve` command.

Note that a `plan_id` is computed at run start, so the **first run of a new or changed plan is
refused by design** — that is the mechanism by which a changed plan needs its own approval.

An unavailable approval store returns `503` with a string `detail` explaining the database fault.
It does not ask you to approve the plan again; check the server log and restore database access.

> **The variable configures the server, not the CLI client.** Setting
> `CAO_WORKFLOW_REQUIRE_APPROVAL=1` only on a short-lived `cao workflow run` invocation does not
> configure an already-running CAO server. Set it in the environment that launches that server, or use
> `settings.json`.

> **The environment variable can only turn enforcement ON.** Setting it to `0`/`false` does **not**
> disable a gate that `settings.json` has enabled — only `settings.json` can turn it off. This departs
> from every other CAO setting, where the environment variable wins outright. The reason is that a
> control anything able to set an environment variable could switch off is not a control.

### The first run of any plan is refused

A `plan_id` does not exist until a run starts and computes it, so **a new or changed plan cannot have
been approved yet**. The loop is:

```bash
cao workflow run my-script          # refused; the error carries the plan_id
cao workflow approve plan-v2:<digest>
cao workflow run my-script          # starts
```

Bolt 3 ships the conversational authoring sequence around this loop: create or update the script
(which validates it before writing), present it for review, make the plan-discovery run above, and
surface the refused run's `plan_id` for a human to approve before retrying. The discovery run remains
necessary because the `plan_id` does not exist before run admission computes it.

### A refused plan is remembered

A refused start writes no run row, and an approval gets a row only once it is granted. So that a
plan waiting for a person does not vanish, each refusal for a plan with no approval is also recorded
in the `workflow_plan_request` table: one row per `plan_id`, with the workflow name and the first and
last time it was refused. This applies to all three places the gate runs: `POST /workflows/runs`,
`POST /workflows/runs:submit` and a resume. While approval is required, `GET /needs-you` lists a
request until `workflow_plan_approval` has a row for the same `plan_id`
([API](api.md#events-and-ag-ui)). Approval is a decision about one exact script, so do not approve
a plan to clear a list item.

- **It is not an approval.** The gate never reads this table; only the approval store decides.
- **It is not a run.** A refused start still leaves no `workflow_run` row. A refused resume leaves
  the run row and its generation as they were, and adds only this plan-level row.
- **Only a plan that needs approval is recorded.** A refusal because CAO could not compute a plan
  identifier (`503`), one because the approval store could not be read (`503`), a YAML run and a run
  with approval turned off all write nothing.
- **A failed write changes nothing for the caller.** It is logged, and the refusal is the same `403`.
- **Nothing is deleted.** Approving closes the item and keeps the row. An edited plan has a new
  `plan_id`, so the request for the old one stays listed, and so does the request of a workflow
  that was deleted. There is no way to dismiss a request yet; that is planned for a later change.
- **Turning approval off hides the items, it does not delete them.** While approval is not
  required the plan runs without one, so nothing is waiting for a person and `GET /needs-you` lists
  no plan item. The stored requests show again if approval is turned back on.

### What approval is, and is not

- **Idempotent.** Approving twice changes nothing and reports the original approver and timestamp, so
  "I just approved this" is distinguishable from "this was approved earlier by someone else".
- **Not revocable.** There is deliberately no revoke, update or expiry. An update path could point an
  existing approval at a changed plan, which would let work nobody reviewed execute with a genuine
  approval behind it.
- **Recorded with the local OS account as the approver.** That value is **provenance, not identity** —
  nothing verifies it.
- **A same-user local control, not a privilege boundary.** CAO runs as the invoking user, so a
  determined local script can edit the settings or the approval record directly. What the gate provides
  is that a changed script, changed inputs or a changed repository state cannot execute unnoticed
  under an approval granted for a different plan. It does not bind agent profiles or memory content;
  see [What an approval does not cover](#what-an-approval-does-not-cover).
- **Fail-closed while enabled**: a run whose manifest is missing or unreadable is refused rather than
  admitted.

### Memory is frozen too, and the copy the agent sees is redacted

A script-tier run resolves CAO memory **once at admission, before the approval check**, using the run root's
project memory and global memory (no session scope or curator). The run row stores the digest of the full
resolved content. At the first terminal CAO records the bounded, redacted block in the manifest, then gives
that recorded copy to the first terminal, every later terminal, and every resume. A run with no terminal
stores only the digest, not a memory block. **Editing CAO memory after admission does not change what the run
sees.** After a restart or a resume before the first terminal, CAO re-resolves non-empty admission memory
and refuses to create a terminal when the digest differs. An empty admission block (including one from a
resolution error) remains empty without re-resolution or a persisted memory record, rather than using live
memory at a later step.
With approval enforcement off, if memory is switched off at the first terminal and back on before a later
terminal, the first sees no memory while the later terminal receives and records the held admission block.
Memory content is not part of plan identity; the memory-enabled setting is recorded at the
approval check while approval enforcement is on, and changing it stops further agent launches for
that run while enforcement remains on.

One consequence is worth stating plainly, because it differs from a non-workflow terminal:

> **On a workflow-driven terminal the injected memory block is the frozen, REDACTED copy**, and it is truncated if
> the manifest's size bound bites (recorded as `memory.truncated`). A terminal you start yourself still receives
> the live, unredacted block. The frozen copy is what makes a replay byte-identical to the original run — and it
> means a secret sitting in curated memory stops reaching the agent's context on this path.

The recorded hash covers the full resolved content, taken **before** redaction, so it identifies what was resolved
rather than what survived the redaction rules of the day.

This run-level resolution trades away four behaviors: the first step no longer gets curator steering by its
prompt; a script that puts steps in a named session does not get that session's memories; a step whose
`working_directory` belongs to a different project gets the run root's project memories instead; and script
runs receive the v1 memory block regardless of `memory.injection.mode`, including when it is set to v2. Script-run
terminals never write memory into provider project files, even when the legacy
`memory.injection.write_project_files` setting is on. An existing project file written earlier by another
terminal in the same directory can still be read by the provider at startup; it is **not covered by the
freeze**. Keep the legacy setting off if you rely on approvals.

### What an approval does not cover

An approval binds the script source, its resolved inputs, the state of the run's
working directory when the run is admitted, the installed agent profile set (every profile's
source text plus the files `cao install` wrote for it, including the shared OpenCode `opencode.json`,
which is bound whole because OpenCode reads the whole file, so an edit to your own key in it also moves
every `plan_id`), and the operator's non-empty `ephemeral` and `model_tiers` settings blocks
for script-tier steps. For a Git repository the directory state is
the commit and the worktree changes, not the path, so two checkouts in the same state share one
approval. For a directory outside any Git repository it is the directory's canonical path plus its
device and inode, so the path cannot be pointed at a *moved-away* directory's replacement, or at a
different mount, under an existing approval — but still nothing about the files inside it, and not a
directory deleted and created again at the same path (see the inode-reuse item below).

For script-tier steps, the operator's non-empty `ephemeral` or `model_tiers`
settings block also contributes to the plan identity on a new run; empty blocks
do not. A run already admitted retains its frozen manifest and approval, but
unexecuted steps read the **current** ephemeral policy and tier table. Changing
either block after admission can therefore affect later steps without changing
the frozen plan; a new run with the changed block needs its own approval.

Everything else is read when a step runs, so a new run of an approved plan can do something different
from what was reviewed and still match the same `plan_id`:

- **Agent profile edits within one run.** A profile edit after a run is admitted is caught at the
  next agent launch in that run (`plan_inputs_changed`); the next NEW run gets a new `plan_id` and is
  refused until re-approved. What a profile edit cannot change is a run that already launched its
  steps.
- **Memory content.** An approval binds the plan, not memory content, and that is by design.
  **Anything that can write to the run's project scope or to global memory can change what an
  approved plan's agents are told, up to the moment that run is admitted.** That includes an agent
  calling the `memory_store` tool. Admission reads neither session memories nor agent-scope lessons.
  Memory content is not part of the `plan_id`, so a later run of an approved plan sees memory as it
  stood at that run's admission. Within one run, every terminal and every resume gets the recorded copy (see
  [Memory is frozen too](#memory-is-frozen-too-and-the-copy-the-agent-sees-is-redacted)). Only the
  memory-enabled setting is checked, and only within a run. An opt-in memory pin that would tie an approval to memory content is
  #1679.
- **Files in a non-Git working directory.** The `plan_id` records which directory it is — its path and
  its device and inode — not what is inside it. Files added, changed or removed there after approval
  are used by the next run under the original `plan_id`. A directory *moved or renamed away* and
  replaced by another at the path is caught, and so is a different filesystem mounted at the path;
  rewriting the *contents* is not.
- **A non-Git root deleted and created again at the same path.** The device and inode pair is the
  filesystem's identity for the directory, and filesystems **reuse inode numbers**. On ext4 and XFS —
  the Linux defaults — a `rm -rf <root> && mkdir <root>`, or any tool that wipes and recreates the
  directory, often gives the new directory the inode number that was just freed, on the same device.
  The pair is then unchanged, so the `plan_id` is unchanged and the new directory keeps the approval,
  exactly as a rewrite of the old directory's contents does. A directory that is **moved away** rather
  than deleted keeps its inode allocated, which is why that case is always caught. The same gap
  applies to a **Git** root replaced within a run or across a resume: the per-run launch guard binds a
  Git root by the same pair, so the move-away case is caught, and the delete-and-recreate case is not.
  A stronger identity
  — a birth time, where the platform exposes one — is tracked in #1050; `os.stat` does not supply one
  on Linux.
- **A non-Git root on a filesystem with no usable inode.** Where the filesystem reports no inode for
  the directory, the root falls back to path-only identity and the manifest records
  `root_identity.bound: false` with its reason. Such a plan is approvable, and on that filesystem a
  directory replaced at the same path does reuse the approval, exactly as every non-Git root did before
  the device/inode binding. The unbound marker is part of the `plan_id`, so the weaker binding is
  visible in the identifier you approve rather than silent.
- **Managed `.env` values a profile references.** A profile's `${VAR}` placeholders are resolved from
  the CAO-managed `.env` file (`cao env set`) when the step launches. The placeholder text is bound; the
  value is not, because that file is where credentials live and a digest of the substituted text would
  carry a hash of each credential into an identifier that is logged and displayed. Changing a referenced
  value with `cao env set` does not change the `plan_id`.
- **MCP servers from installed agent plugins, for providers that receive them at launch.** Where
  `cao install` materialises agent-plugin MCP servers into a file the provider reads (the Kiro agent
  JSON, the shared OpenCode `opencode.json`), they ARE bound: an agent-plugin install or uninstall
  rewrites those files for every installed profile, so it moves every `plan_id`. For the providers that
  receive agent-plugin MCP servers at launch instead (`with_plugin_mcp`: Claude Code, Codex, Copilot,
  Kimi, Cursor, Grok, OMP, Antigravity, MiniMax, Vibe), nothing on disk changes for the profile, so adding or
  removing an agent plugin does not change the `plan_id` there.
- **Kiro launch inputs `cao install` does not write.** The files a Kiro agent's `resources` point at,
  other than the installed context copy, and the global Kiro `mcp.json` when a profile opts in with
  `useLegacyMcpJson` (`includeMcpJson`), are read by Kiro at launch and are not part of the `plan_id`.
- **Installed skills.** The skill catalog under the CAO skills directory is injected into a launching
  agent's context and is not part of the `plan_id`.
- **A same-name profile shadowed in a lower-priority directory.** Only the profile that wins
  resolution, plus the files `cao install` wrote for that name, is bound; a same-named file in a
  directory that loses resolution is not.
- **The reserved ephemeral namespace.** Ephemeral profiles are created by the run after admission and
  are bound on their own path, so they are outside the installed-set digest by design.

Each of these is a launch input the next run reads live. Binding any of them is a separate change from
#827; the `.env` case needs a design that does not leak values, and the others need a product ruling on
whether an operator's agent-plugin or skill change should invalidate every approval on every provider
(today it does so only where `cao install` writes the servers to disk).
- **Repository changes after admission.** The repository state is read once, when the run is
  admitted. Changes made after that, including while a submitted run waits for background-drive capacity, are not
  detected.
- **Agents a step delegates to** with assign or handoff. They run with their current profiles,
  including creator-owned ephemeral agents through that separate claim/launch path. A step naming
  a reserved ephemeral name with `agent=` is refused; a script step declaring `agent_spec` is
  checked through its run-owned claim instead.

With API authentication off, which is the default, any process running as you can change these inputs,
and can also run `cao workflow approve`. The gate makes sure that a changed script, changed inputs,
changed repository state, or a working directory that is no longer the same directory can't run
unnoticed under an approval granted for something else. It doesn't detect changes to the inputs listed
above.

1. **Six manifest fields are omitted rather than recorded** — provider, model, profile, permissions,
   limits and retry policy. Script-tier steps are discovered by executing the Python, so those values
   have no run-level existence at freeze time; they are covered transitively by the source hash,
   because changing any of them means editing the script.
   While approval enforcement is on, the profile set and the memory-enabled setting are recorded at
   the approval check; the run refuses to launch further agent steps if either changes while
   enforcement remains on.

> **Stale source-hash rejection now runs** (issue #583 Bolt 3). This section previously listed it as a
> second gap. `cao workflow update` and the `workflow_update` tool both require the `content_hash` you
> last read, and the write is refused if the spec has moved on since — so an edit made from a stale read
> is stopped rather than silently overwriting someone else's. Do not work around it by re-reading the
> hash immediately before writing: a hash read from the file you are about to overwrite always matches,
> which removes the check instead of satisfying it.

## See also

- [docs/workflow-scripts-authoring-guide.md](workflow-scripts-authoring-guide.md) — the
  shim-contract deep-dive: `run_step`/`emit_output`, the no-retry determinism obligation,
  fan-out and `step_id`, and the `reuse_terminal_id` 422 trap.
- [`docs/examples/`](examples/) — runnable scripts, each with a matching e2e test:
  - [`loop_example.py`](examples/loop_example.py) — sequential loop, default `step_id` counter.
  - [`conditional_example.py`](examples/conditional_example.py) — branching, explicit `step_id` per branch.
  - [`fanout_example.py`](examples/fanout_example.py) — concurrent fan-out via `ThreadPoolExecutor`.
  - [`loop_raw_http_example.py`](examples/loop_raw_http_example.py) — the same loop with no shim, raw `urllib` against the identity env vars.
- [`examples/showcases/pr-health/`](../examples/showcases/pr-health/) — a
  deterministic open-PR health scorer with comment-only notifications, an
  epoch-bounded notification lifecycle (fixed grace periods, a 90-day re-entry
  cooldown, and lifetime caps past which decisions are report-only), a
  journal-visible per-PR decision record, and a biweekly scheduled-flow example.
  Its apply mode is gated by plan approval rather than by prompt prose.
- [`skills/cao-workflow/SKILL.md`](../skills/cao-workflow/SKILL.md) — the agent-facing skill that teaches this lifecycle.
