# Comprehension Gate

This example pauses a coding workflow after each Round-1 review, so that you understand the reviewed slice before the work goes on. A read-only `comprehension_gate_coach` teaches you the slice with the bundled `cao-code-coach` skill. The supervisor goes on only after the coach certifies your understanding, or after you skip or waive the gate.

## What it shows

- `comprehension_gate_supervisor` runs the built-in `developer` and `reviewer` on slices of at most about 80-120 changed code lines.
- After each Round-1 review, the supervisor assigns `comprehension_gate_coach` and holds the edit requests of `reviewer`.
- `comprehension_gate_coach` sends `COACH_READY`, then asks you one question per turn in its own tmux window.
- You decide each Reviewer finding with the coach: `ACCEPT`, `REJECT_FALSE_POSITIVE`, or `MODIFY`.
- The coach reports one of three `GATE_STATUS` results to the supervisor: `MASTERY_CERTIFIED`, `SKIPPED_MECHANICAL` (you skip a purely mechanical slice), or `STOPPED_BEFORE_MASTERY` (you stop or the slice is too large).

## Flow

```text
you      supervisor               developer     reviewer        coach
 |--- task -->|                       |             |             |
 |            |-------- slice ------->|             |             |
 |            |<---- slice ready -----|             |             |
 |            |---------- review request ---------->|             |
 |            |<--------- Round-1 review -----------|             |
 |            |-------------- slice + review report ------------->|
 |            |<------------------ COACH_READY -------------------|
 |<------------------- one question per turn ---------------------|
 |------------------ your answers and decisions ----------------->|
 |            |<-------------- GATE_STATUS report ----------------|
 |            |--- ACCEPTED_EDITS --->|             |             |
```

The diagram shows a gate that ends with `MASTERY_CERTIFIED`. In it, `supervisor` is `comprehension_gate_supervisor` and `coach` is `comprehension_gate_coach`. The supervisor sends `ACCEPTED_EDITS` and each blocking finding without a decision to `developer`, and your `REJECT_FALSE_POSITIVE` reasons to `reviewer`. If nothing is left to change or to dispute, it starts the next slice. If a blocking finding is still open after 3 review rounds, it stops and reports to you.

## Prerequisites

- A clone of this repository that contains this example, and `uv`. Run every `cao` command below with `uv run`, from the root of this clone. Then the server seeds the bundled `cao-code-coach` skill from this checkout, not from an older global `cao` install that can lack the skill.
- tmux (`tmux -V`), and Claude Code installed and logged in. This example targets Claude Code only.
- Keep `CAO_ENABLE_SENDER_ID_INJECTION` at its default (`true`), so `send_message` includes the `[Message from terminal <id>. ...]` line that `comprehension_gate_supervisor` checks on `GATE_STATUS` callbacks.
- A git project with a small coding task.
- The built-in `developer` and `reviewer` need no install, and they run on the provider of the supervisor. A profile of your own with the same name can replace them. Step 2 of [Run it](#run-it) checks for this.

## Run it

1. In a first terminal, at the root of this clone, install CAO and start a server with a new, empty CAO home. If another `cao-server` already runs, first run `export CAO_API_PORT=9890` in this terminal and in the second one.

   ```bash
   uv sync
   CAO_HOME_DIR="$(mktemp -d)" && export CAO_HOME_DIR && echo "$CAO_HOME_DIR" && uv run cao-server
   ```

   CAO keeps its own profile store, context copies, skills, and database in `CAO_HOME_DIR`, so the temporary home keeps the contents of your own CAO home out of this example. It does not hide the provider folders in your `$HOME` that CAO also reads, such as `~/.kiro/agents/`, so step 2 checks the source of both workers. On start, the server seeds the bundled skills into the temporary home. The `&&` chain starts the server only after `mktemp` succeeds: with an empty `CAO_HOME_DIR`, CAO uses your own CAO home.

2. In a second terminal, at the root of this clone, use the same CAO home, check the skill and both workers, and install the two profiles:

   ```bash
   export CAO_HOME_DIR=<the path that the first terminal printed>
   uv run cao skills list
   uv run cao profile list
   PROVIDER=claude_code
   uv run cao install examples/basics/comprehension-gate/comprehension_gate_coach.md --provider $PROVIDER
   uv run cao install examples/basics/comprehension-gate/comprehension_gate_supervisor.md --provider $PROVIDER
   ```

   The skill list must show `cao-code-coach`. If it does not, `comprehension_gate_coach` stops at its first step.

   In the profile list, `SOURCE` must be `built-in` for `developer` and for `reviewer`. If it is not, a profile of your own replaces the built-in one: stop, and resolve the conflict before you launch. If `SOURCE` is `kiro`, the profile comes from `~/.kiro/agents`: `uv run cao config set agents.disabled_dirs '["~/.kiro/agents"]'` turns off that folder in this CAO home only. Then list the profiles again.

3. In the second terminal, launch the supervisor on your project. CAO attaches this terminal to the new tmux session.

   ```bash
   PROJECT="$(cd <your-project> && pwd)" &&
   uv run cao launch --agents comprehension_gate_supervisor --provider $PROVIDER --working-directory "$PROJECT" --session-name cao-comprehension-gate
   ```

   The `&&` stops the launch if `cd` fails, so the agents never start in this clone. If a tmux session named `cao-comprehension-gate` already exists, the launch fails: pick an unused name that starts with `cao-`, and use it in `--session-name` here and in Clean up step 1.

4. Give the supervisor a small task, for example `Add input validation to parse_config, with tests.`

## Work with the coach

1. When the coach is ready, the supervisor gives you the terminal ID of the active coach. Press `Ctrl+b`, then `w`, and select the `comprehension_gate_coach-` window. If more than one `comprehension_gate_coach-` window exists, press `Ctrl+b`, then `:`, and enter `list-windows -F "#{window_name} #{@cao_terminal_id}"` to find the window with this ID: the window name does not contain it. `q` closes the list.
2. Answer each question in your own words. After each feedback turn, reply `continue` to get the next question. The coach certifies you only at a score of 3 or more in each of its 4 areas.
3. Decide each open Reviewer finding: `ACCEPT`, `REJECT_FALSE_POSITIVE`, or `MODIFY`. If the review found nothing for this part, the coach skips triage. If a gap remains after triage, choose to revisit it or stop and resume later.
4. When the coach has sent its report, go back to the supervisor window:
   - On `MASTERY_CERTIFIED` or `SKIPPED_MECHANICAL`, the supervisor routes your decisions and continues. In a split, it first opens the gates of the remaining parts.
   - On `STOPPED_BEFORE_MASTERY`, the supervisor routes nothing yet. For `slice too large`, it opens one gate for each part of the split that you gave the coach, one after the other. For any other reason, it waits until you tell it in the supervisor window to resume the gate with a new coach, or to waive the gate.
     On resume, the new coach asks only about remaining gaps, untested areas and findings without a reported decision for this part. If a coach exits without a report, the last report for this part still applies.

- For a purely mechanical slice (a lockfile, a rename), type `SKIP_GATE: <reason>` in the coach window.
- To stop early, tell the coach. Its report keeps your decisions and lists each finding that you did not decide.
- To waive the gate, type `I waive the gate for this slice.` in the supervisor window. The supervisor closes the open coach with `delete_terminal` and opens no gate for the remaining parts of a split. It sends each blocking finding without a reported decision to `developer`, and reports the other undecided findings to you.

## Clean up

1. Detach from tmux (`Ctrl+b`, then `d`). Then, in the second terminal, stop the session that your own launch in step 3 of [Run it](#run-it) created. If you picked another name there, use it in place of `cao-comprehension-gate`. Never stop a name whose launch failed because it was already in use. If no launch succeeded, skip this step.

   ```bash
   uv run cao shutdown --session cao-comprehension-gate
   ```

   Take the name from your own launch command, not from `cao session list`: that list shows every `cao-` tmux session on this machine, also those of another CAO server.

2. Stop `cao-server` with `Ctrl+C` in the first terminal. Then remove the temporary CAO home in that terminal:

   ```bash
   rm -rf -- "${CAO_HOME_DIR:?}"
   ```

For Claude Code, `cao install` writes only into `CAO_HOME_DIR`: the profile copy in `agent-store/` and the context copy in `agent-context/`. So step 2 removes every copy, and no stale profile stays loadable. At launch, CAO can also set `skipDangerousModePermissionPrompt` in `~/.claude/settings.json`. That is a Claude Code setting, not an agent copy, and this cleanup leaves it.

## Tool enforcement

- On Claude Code, CAO blocks the tools that the `reviewer` role does not grant: the shell, file writes, `WebFetch`, and `WebSearch`.
- These native blocks skip MCP tools, and the role grants all of `@cao-mcp-server`. So "call only `load_skill` and `send_message`" is a prompt rule on every provider.
- On a soft-enforcement provider, such as Codex, every limit in these profiles is a prompt rule.
- Do not add `allowedTools` to `comprehension_gate_coach.md`, and do not launch with `--yolo`. Both can remove the role limits.

See [Tool Restrictions](../tool-restrictions/README.md) and [Provider Enforcement](../../../docs/tool-restrictions.md#provider-enforcement).
