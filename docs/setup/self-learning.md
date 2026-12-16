---
feature: self-learning
title: Set up self-learning
applies_to: cao config set, cao profile validate, cao install, cao memory promote, report_outcome, list_outcomes
user_steps: [3, 7]
consent_before: [2, 3, 4, 5, 6, 7, 8]
touches: [settings.json, supervisor profile, installed agent profile, agent outcomes, agent memories]
undo: false
---

# Set up self-learning: a runbook an agent can follow

Use this when you ask your agent to record work outcomes and let a retrospector
suggest improvements. Follow the steps in order; stop at the first failed check.
This is an opt-in feature, not an automatic change to agent instructions.

**Why a runbook.** Learning can fail quietly: an agent may skip a disabled
outcome, a missing retrospector handoff leaves outcomes unreviewed, and
promoting a lesson changes a shared profile. Each step checks the last action.
For the feature's behavior and risk levels, see [Self-learning](../self-learning.md).

## Before you start

- You need a working server, a supervisor profile you own, and a provider you
  have already installed. In a disposable rehearsal, use `mock_cli` instead.
- `memory.enabled` defaults to true; `memory.learning_enabled` and
  `memory.instruction_promotion_enabled` default to false. Promotion is a
  separate, higher-risk user decision, not a prerequisite for a dry run.
- A profile may include sensitive project context. Never put credentials,
  transcripts, logs or source files into outcome notes or memories.
- macOS or Linux only; on another OS stop and ask.

### Rules for the agent

1. Stop at the first failed check. Never treat a disabled result, a 503, or a
   missing lesson as evidence that learning succeeded.
2. Ask for explicit OK before steps 2, 3, 4, 5, 6, 7 and 8. A user step is the
   user's action: hand it over, then wait for confirmation.
3. Never run promotion with `--apply` yourself. It edits a shared profile;
   the user reviews the proposed additions and runs it, if desired.
4. Do not print secrets, dump process variables, or inspect credential files.
   Report names of required variables, never their values.
5. Use the user's actual profile name and path. Never guess a writable path or
   edit a built-in agent profile.

## The steps at a glance

1. Back up the settings and identify the profile.
2. Probe commands, turn on outcome capture and check the server's setting.
3. Ask the user to approve the supervisor SOP diff.
4. Install and verify the retrospector.
5. Record and list one outcome.
6. Review a lesson and a promotion dry run.
7. The user decides whether to apply a promotion.
8. Undo, with the user's OK.

## 1. Back up and identify the target

Follow [Back up `settings.json`](snippets.md#back-up-settingsjson) and keep the
printed backup or absence marker path for Undo. Ask for the path of the
**user-owned** supervisor profile; keep an unchanged copy of that file before editing.
Replace the placeholder with the user-approved exact path, then record the
printed profile backup path for steps 4 and 8. Check the profile and settings
location without reading secrets:

```bash
cao config path
cao profile validate <user-owned-supervisor.md>
PROFILE='<user-owned-supervisor.md>'
PROFILE_BACKUP="$PROFILE.bak.$(date +%s)"
test ! -e "$PROFILE_BACKUP" || { echo 'backup already exists: stop'; exit 1; }
cp -p "$PROFILE" "$PROFILE_BACKUP"
printf 'Profile backup: %s\n' "$PROFILE_BACKUP"
```

**What you should see:** a single settings path and a successful validation
for the specific profile the user identified. If its path differs from what
the user expects, stop and ask rather than editing a different profile.

## 2. Probe the build and enable outcomes

First [find the server's Python](snippets.md#find-the-servers-python), then
probe the commands, rather than relying on a version number:

```bash
cao config set --help
cao install --help
cao memory promote --help
cao profile show retrospector
```

**What you should see:** help for `config set` and `install`; the promotion
help shows `--profile-path`, `--min-recalls` and `--apply`; the built-in
retrospector profile is shown. Stop if any probe fails.

With the user's OK, enable outcome capture in the server's settings:

```bash
cao config set memory.learning_enabled true
printf 'header = "Authorization: Bearer %s"\n' "${CAO_AUTH_LOCAL_TOKEN:-}" | curl --config - -fsS "http://127.0.0.1:${CAO_API_PORT:-9889}/settings/memory"
```

**What you should see:** the server response has `learning_enabled: true`
and `settings_readable: true`. The CLI's settings path may not be the
server's if it was started with `CAO_HOME_DIR`; if they disagree, stop and
ask for the server's settings path. On an auth-enabled server, the user must
have already provisioned the client's `CAO_AUTH_LOCAL_TOKEN`; the bearer is
sent on stdin rather than exposed in a `curl -H` process argument. Follow
[restart and health](snippets.md#restart-the-server-and-wait-for-health)
with the user's OK if the running server has not picked up the change. A 503
means unreadable settings, not that the user opted out.

## 3. The user approves the supervisor SOP

> **User step.** Show the following *proposed* change to the user for their
> own supervisor profile. Adapt the wording to their SOP. The user approves
> the actual diff before anyone edits it.

```diff
+ After each meaningful work item, call the report_outcome MCP tool with a
+ short task_label, success, and 1–3 sentences of conclusions-only
+ friction_notes (or empty on success). If it returns disabled: true, skip
+ the learning step; never send logs, secrets, transcripts, or file contents.
+ After reporting, hand off to the retrospector with the session name and
+ ask it to read list_outcomes, identify one recurring lesson, and store it
+ under the affected worker's profile, not the retrospector's profile.
```

After the user's approval, apply **only** that approved change to their
profile, then check:

```bash
cao profile validate <user-owned-supervisor.md>
```

**What you should see:** the user's approved diff in that same profile and
successful validation. If the provider uses another copy of the profile,
stop and verify which copy it loads before continuing.

## 4. Install the retrospector

With the user's OK, install the built-in profile for the provider the user
already uses, and reinstall the approved supervisor profile so that provider
loads the reviewed SOP (substitute the user's paths and provider). In a fresh
shell, set `PROFILE_BACKUP` to the exact backup path recorded in step 1:

```bash
PROFILE_BACKUP='<recorded-backup-path-from-step-1>'
cao install <user-owned-supervisor.md> --provider <installed-provider>
cao install retrospector --provider <installed-provider>
cao profile show <supervisor-profile-name>
cao profile show retrospector
diff "$PROFILE_BACKUP" '<user-owned-supervisor.md>'
```

**What you should see:** each install prints `✓ Agent '<name>' installed successfully`
and a `✓ Context file:` line. Only `kiro_cli`, `copilot_cli` and `opencode_cli`
also print `✓ <provider> agent: <file>`.
`diff` shows only the approved SOP change compared with the recorded backup
and exits 1 for that expected difference; stop if it shows unrelated changes,
no change (exit 0), or an error (exit greater than 1). `cao profile show` only
displays prompt length, not SOP text. Confirm the provider loads the reinstalled profile.
The retrospector
resolves with an `mcpServers: cao-mcp-server` entry. After launch,
its MCP tool list must include `list_outcomes` and `store_lesson`. Follow [reconnect your MCP
connection](snippets.md#reconnect-your-mcp-connection) if the provider does
not yet list those tools. Installation is not evidence that it ran: the
supervisor must actually hand off after a work item.

## 5. Record an outcome and read it back

Choose an unused session name with `cao session list`. For providers with a
confirmation gate, including `claude_code`, `codex` and `kiro_cli`, preview
the launch with stdin closed. Skip the preview for `mock_cli`, which starts
a session immediately.

```bash
cao launch --agents '<supervisor-profile-name>' --provider '<installed-provider>' --headless --session-name '<learning-smoke-session>' </dev/null
```

**What you should see:** the tool policy and `Proceed? [Y/n]: Error:` with
exit status 1. Check `cao session list` again to confirm the name is unused,
then show the policy to the user. Follow any provider-specific pre-launch
instructions in [the install guide](install.md#9-launch-with-an-explicit---provider).
With the user's OK, launch with `--auto-approve` and send the smoke request.

```bash
cao launch --agents '<supervisor-profile-name>' --provider '<installed-provider>' --headless --session-name '<learning-smoke-session>' --auto-approve
cao session send 'cao-<learning-smoke-session>' "Call report_outcome with task_label 'learning-smoke' and success true, then call list_outcomes. Reply with the outcome_id, the count, and the task_label and success of the newest listed entry."
```

Do not use an HTTP write as a substitute for this in-pane check: the
MCP call resolves the session from the pane's `CAO_TERMINAL_ID`.

**What you should see:** both tools return `success: true`. The supervisor's
reply includes the `outcome_id`, a `count` of at least 1, and the newest listed
entry's `task_label` of `learning-smoke` and `success` of `true`.
`disabled: true` means learning is off. A 503 indicates unreadable settings.
If the server is unreachable, stop instead of treating the failed tool call as
an opt-out.
With the user's OK, stop **only that newly launched session** and verify it
has gone:

```bash
cao shutdown --session cao-<learning-smoke-session>
cao session list
```

`mock_cli` rehearses the send and shutdown but does not prove a real provider
called the MCP tools; keep the provider-side result pending until verified.

## 6. Review lessons and dry-run promotion

Choose another unused name with `cao session list`. For a provider with a
confirmation gate, repeat the step 5 preview with `retrospector` and the new
session name. With the user's OK, launch the installed retrospector and send
it the name of the session you shut down in step 5.

```bash
cao launch --agents retrospector --provider '<installed-provider>' --headless --session-name '<retrospector-session>' --auto-approve
cao session send 'cao-<retrospector-session>' "Call list_outcomes with session_name='cao-<learning-smoke-session>' and confirm the learning-smoke outcome."
```

`list_outcomes` reads retained outcomes by name after shutdown and defaults
to the retrospector's current session. For a real work item, provide its
session name and ask the retrospector to store one *generalizable*,
conclusions-only lesson for the worker profile with `store_lesson`. Use
reviewed lessons from real work for promotion.

**What you should see:** the matching smoke outcome. When a real lesson is
stored, `store_lesson` returns `success: true`, a `key`, `scope: agent` and
a `scope_id` matching the worker profile. Ask the retrospector to report
those fields.

Shut down the new session with `cao shutdown --session 'cao-<retrospector-session>'`
and verify it is gone with `cao session list`. Ask the worker to recall
the lesson during normal work. Repeated recalls reinforce a lesson. The
default threshold is three. A stored lesson is advisory until explicitly recalled.

Once a real lesson has enough recalls, preview its proposed changes to the
user-owned, writable worker profile:

```bash
cao memory promote <worker-profile-name> --profile-path <user-owned-worker.md>
```

**What you should see:** `Promotion plan for` followed by an itemized
`[add]` or `[update]` entry with a recall count, and `DRY RUN — nothing
written. Pass --apply to promote.` The profile file must remain unchanged.
If the command instead says `No promotable lessons`, stop and gather genuine
reinforcement; never lower the threshold on a real profile merely to make
the check pass. A **scratch-only** rehearsal may use `--min-recalls 1` for
one throwaway lesson; it is not an operational recommendation.

## 7. The user decides about promotion

> **User step.** The user reads every proposed addition, rejects irrelevant
> or sensitive lessons, and decides if instructions should change at all.
> No automatic apply and no agent-initiated promotion.

If the user explicitly chooses to apply, they first enable the separate
promotion gate and confirm the server's memory settings. Then **the user**
runs the same preview and the apply command in their own terminal, using
the profile path they verified in step 1:

```bash
cao config set memory.instruction_promotion_enabled true
printf 'header = "Authorization: Bearer %s"\n' "${CAO_AUTH_LOCAL_TOKEN:-}" | curl --config - -fsS "http://127.0.0.1:${CAO_API_PORT:-9889}/settings/memory"
cao config get memory.instruction_promotion_enabled
cao memory promote <worker-profile-name> --profile-path <user-owned-worker.md>
cao memory promote <worker-profile-name> --profile-path <user-owned-worker.md> --apply
cao profile validate <user-owned-worker.md>
```

**What the user should see:** the server's response has `settings_readable:
true` and `learning_enabled: true`; `cao config get` prints `true` for the
promotion flag. `/settings/memory` does **not** expose the promotion flag:
confirm the CLI settings path matches the server's configuration location
before applying. The same itemized plan appears before apply, followed by a
promotion summary and successful profile validation. If anything differs,
stop. The
last command changes persistent instructions; agent rehearsal **ends before
this step**, and the user may choose never to perform it.

## 8. Undo what can be reversed

With the user's OK, use `cao session list` to find the smoke and retrospector
sessions you launched in steps 5 and 6. Run the corresponding shutdown
command for each one that is still running, then confirm it is gone.

```bash
cao shutdown --session cao-<learning-smoke-session>
cao shutdown --session cao-<retrospector-session>
cao session list
```

With the user's OK to restore the settings and overwrite their supervisor
profile, follow [the shared settings Undo](snippets.md#back-up-settingsjson)
with the path printed by the settings backup. Restore the supervisor profile
from the **exact recorded backup path** from step 1, then reinstall it with
the same provider and flags as step 4.

```bash
PROFILE_BACKUP='<recorded-backup-path-from-step-1>'
cp -p "$PROFILE_BACKUP" '<user-owned-supervisor.md>' &&
  cao install '<user-owned-supervisor.md>' --provider '<installed-provider>' &&
  cao profile validate '<user-owned-supervisor.md>'
```

If the user performed step 7,
they also restore the worker profile's pre-promotion copy or carefully revert
only the reviewed `## Learned Patterns` entries. The user decides whether
to remove their installed retrospector profile and retained outcomes/memories;
do not delete historical records without their approval. CAO has no supported
outcome-deletion command; existing outcomes remain after this rollback, so
this guide's `undo` flag is false. Restart the server if the restored settings
are not active.

Repeat the step 2 curl command to check the original learning flag. Run
`cao config get memory.instruction_promotion_enabled` to check the original
promotion flag from the verified settings location. If you used a worker
profile in step 6 or 7, run `cao profile validate '<user-owned-worker.md>'`.

**What you should see:** the original flag values and successful profile
validation. Check that the lines approved in step 3 are gone from the restored
source, the installed `agent-store/<supervisor-file-stem>.md`
beside `settings.json` (see `cao config path`), and the `Context file` shown by
the reinstall. Restoring flags does not erase outcomes.

## Symptom → fix

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `disabled: true` | Learning flag off | Recheck step 2's server settings with the user |
| 503 on outcomes | Server cannot read settings | Fix permissions/path before step 5 |
| No new outcome despite a running supervisor | SOP not followed or wrong pane | Check steps 3 and 5 |
| No promotable lessons | No eligible recalled agent-scope feedback/project memory | Follow step 6, do not lower a production threshold |
| Apply refuses promotion | Promotion flag off, or built-in profile path | User checks gate and writable profile in step 7 |

## FAQ

**Can the agent do the whole thing?** No. The user approves the SOP change
and alone decides whether to apply a promotion.

**What leaves this machine?** Outcome and lesson text travels to the CAO
server and may be included in the provider's context when agents read it.
Do not put secrets or project contents in either.

## Report to the user

Report the validated supervisor diff, the server's learning flag, the
installed retrospector, the matching recorded and listed outcome, the dry-run
itemized plan and the user's decision on applying it. Explain the undo in
step 8 and keep any unchecked real-provider or browser behavior pending.
