---
feature: lower-cost
title: Set up a cache time and a context limit to lower the cost of your agents
applies_to: cao config list with server.claude_prompt_cache_ttl, server.claude_auto_compact_tokens and server.codex_auto_compact_tokens; cao profile show and validate; cao launch --headless --working-directory
user_steps: [6]
consent_before: [3, 4, 5, 7, 8]
touches: [settings.json, an agent profile, ~/.claude/settings.json, a short test session, running agents when they are started again]
undo: true
---

# Lower the cost of your agents: a runbook an agent can follow

Ask your agent to "lower the cost of my agents". It finds out what applies to you, recommends a
cache time and a context limit, or no change, and checks the values that are really in use.
[What the settings do](../long-running-agents.md) · [Profile keys](../agent-profile.md#cache-lifetime-and-compaction)

**Why a runbook.** `cao config set` can succeed while nothing changes for your agents:

- an old Claude Code, or a switch such as `DISABLE_PROMPT_CACHING` in the shell: the **next launch fails**;
- a Claude Code settings file whose `env` block sets the same thing: it wins, and CAO doesn't check it;
- an agent that is already running: it keeps the old value until it is started again.

## Before you start

- **"Change nothing" is a valid result.** Step 2 says when. Don't promise a saving: you can't see the bill.
- **You need a CAO build with the three settings.** Step 3 checks for them. The version number can't tell you.
- **CAO sets these for Claude Code and Codex only.** For Codex there is a context limit and no cache time.
- **Prerequisites:** a running `cao-server`, and a logged-in Claude Code or Codex. macOS or Linux.
  `cao setup show snippets` prints the [shared blocks](snippets.md).

### Rules for the agent

The operator is responsible for the server. The user is the person you work for. They may be the same person.

1. **Stop at the first failed check** and report it. Don't guess past a refusal.
2. **Ask for the user's explicit OK before** each settings or profile write, each launch, and each
   stop or restart: steps 3, 4, 5, 7 and 8.
3. **Never print secrets.** No bare `env` or `printenv`, and never print a settings file or a profile.
4. **Ask one question at a time.** Don't ask again for something you already have.
5. **Don't stop the session you run in.** The user starts that one again.

> **User step.** Marks a step you hand to the user. Wait for them to say it's done.

## The steps at a glance

1. Ask what applies.
2. Recommend, and let the user decide. "Leave it" ends here.
3. Preflight: the build, the server's CAO home, the values in use today.
4. Back up and write.
5. Start a test agent.
6. The user reads the values in use.
7. Start the real agents again.
8. Undo, if needed.

## 1. Ask what applies

Run `cao session list` and `cao schedule list`. `cao session status '<session>' | grep '^Agent:'` gives a session's
profile name. Then ask the user, one question at a time:

1. How do you pay for this CLI: a subscription, or by usage (an API key or a cloud provider)?
2. Which agents stay open for hours or days, and in which folder does each work?
3. What wakes each of them, and how long is it usually quiet in between?

**Check:** you have an answer for each agent. If the user doesn't know one, say so in step 2 and don't guess.

## 2. Recommend, and let the user decide

**Cache time (Claude Code).** After a pause longer than the cache time, the next request writes the whole
conversation to the cache again. An hour covers longer pauses, but each cache write costs more, and Claude Code can then
[summarize a long conversation](https://code.claude.com/docs/en/settings-reference#idlecompaction) that stays idle for about an hour.

| What you found | Recommend |
| --- | --- |
| A Claude subscription, within the plan's usage | Leave it: the main conversation [already gets an hour](https://code.claude.com/docs/en/prompt-caching#which-ttl-each-request-gets) |
| Billed by usage (also usage credits beyond a plan), and the same conversation often wakes after 5 to 60 quiet minutes | `1h`. On Amazon Bedrock, check that the [model supports it](https://docs.aws.amazon.com/bedrock/latest/userguide/prompt-caching.html#prompt-caching-models) |
| Quiet for less than 5 minutes, or for more than an hour | Leave it: the longer time isn't used |
| A short worker, or an agent that a flow starts fresh each time | Leave it, or `5m` in its profile if the server default is `1h` |

**Context limit.** The CLI summarizes the conversation when it reaches the limit, so later requests are smaller.
The summary can lose details, and making it is a large request too. Claude Code already picks
[a limit for each model](https://code.claude.com/docs/en/model-config#default-auto-compact-thresholds), and so does Codex.
Leave it for short workers, and when nobody has a reason for another number. For an agent that stays open for days and
keeps what matters in files, offer a lower one, for example `200000`. Claude Code needs at least `100000`.

**Where it goes.** A **profile** value reaches only the agents with that profile. A **server default** reaches every
agent of that CLI without its own value, short workers included. With an old Claude Code it stops every Claude launch.

**Check:** the user has chosen a value, or "leave it", for each agent. If the user chose a change, go to step 3. If it is
"leave it" for all agents, [report](#report-to-the-user) and stop, unless one of these values was set in CAO before.

## 3. Preflight

Follow [Find the server's Python](snippets.md#find-the-servers-python). It sets `CAO_PY`, `PORT` and `PID`.
If your shell drops variables between commands, set them again before each block. Then:

```bash
cao config list | grep -E '^server\.(claude_prompt_cache_ttl|claude_auto_compact_tokens|codex_auto_compact_tokens) = '
"$CAO_PY" - "$PORT" "$(LC_ALL=C ps -o lstart= -p "$PID")" <<'PY'
import importlib.metadata, json, sys, time, urllib.request
from cli_agent_orchestrator.constants import CAO_HOME_DIR
with urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/settings/agent-dirs", timeout=5) as reply:
    server_dir = json.load(reply)["agent_dirs"]["cao_installed"]
print("same CAO home" if server_dir == str(CAO_HOME_DIR / "agent-context") else "another CAO home")
installed = importlib.metadata.distribution("cli-agent-orchestrator")._path.stat().st_mtime
started = time.mktime(time.strptime(sys.argv[2].strip(), "%a %b %d %H:%M:%S %Y"))
print("server started after the install" if started > installed else "server started before the install")
PY
```

**What you should see:** three lines, each with `null` or a value, then `same CAO home` and `server started after the
install`. Write down the three values for step 8. Ignore a warning about `max_recall_body_chars`.

- Fewer than three lines: this CAO is too old. Report it and stop. [Updating CAO](../updating.md) is the user's choice.
- `another CAO home`: stop, and ask the operator which CAO home the server uses. A server with a changed `cao_installed`
  folder gives the same message for the right home. Ask the user about that, and go on only if they confirm the home.
- `HTTP Error 401` or `403`: the server wants a login. Say that, stop and ask the user. At any other error, stop too.
- The last line is only a hint from file times. If it says `before`, or CAO runs from a source checkout, ask if the
  server was restarted after the last update. With the user's OK, [restart it](snippets.md#restart-the-server-and-wait-for-health).

Run `claude --version` or `codex --version`. A cache time needs Claude Code 2.1.242 or later, and a context limit
2.1.221. If it is older, stop: the user updates it first. Only 2.1.251 or later can **show** the cache time: say so before you write.

Then look at what counts today, for each folder. The script prints these settings and variable names only:

```bash
AGENT_DIR='<folder the agent works in>'
"$CAO_PY" - "$AGENT_DIR" '<profile name>' <<'PY'
import json, sys
from pathlib import Path
from cli_agent_orchestrator.services.settings_service import get_server_settings
from cli_agent_orchestrator.utils.agent_profiles import load_agent_profile
server = get_server_settings()
for name in sys.argv[2:]:
    profile = load_agent_profile(name)
    for section, key, default in (
        ("claudeConfig", "prompt_cache_ttl", "claude_prompt_cache_ttl"),
        ("claudeConfig", "auto_compact_tokens", "claude_auto_compact_tokens"),
        ("codexConfig", "model_auto_compact_token_limit", "codex_auto_compact_tokens"),
    ):
        own, shared = (getattr(profile, section, None) or {}).get(key), server.get(default)
        source = "profile" if own else "server default" if shared else "not set in CAO"
        print(f"{name}: {section}.{key} = {own or shared} ({source})")
names = {"CLAUDE_CODE_PROMPT_CACHE_TTL", "FORCE_PROMPT_CACHING_5M", "ENABLE_PROMPT_CACHING_1H",
         "CLAUDE_CODE_AUTO_COMPACT_WINDOW", "DISABLE_AUTO_COMPACT", "DISABLE_COMPACT", "DISABLE_PROMPT_CACHING",
         *(f"DISABLE_PROMPT_CACHING_{model}" for model in ("FABLE", "HAIKU", "OPUS", "SONNET"))}
folder = Path(sys.argv[1], ".claude")
for file in (Path.home() / ".claude/settings.json", folder / "settings.json", folder / "settings.local.json",
             Path("/etc/claude-code/managed-settings.json"), Path("/Library/Application Support/ClaudeCode/managed-settings.json")):
    if file.is_file():
        data = json.loads(file.read_text(encoding="utf-8"))
        found = sorted(names & set(data.get("env") or {}))
        found += ["autoCompactEnabled=false"] if data.get("autoCompactEnabled") is False else []
        print(f"{file}: {', '.join(found) or 'none of these names found'}")
PY
```

**What you should see:** three lines for each profile, then one line for each Claude Code settings file that exists.
If a file lists a name, CAO's value may not count: tell the user, and let them decide about their file first.

## 4. Back up and write

With the user's OK, do A or B.

**A. In a profile that the user owns.** Run `cao profile show '<profile name>' | head -1`. If it ends in
`(built-in/provider)`, don't edit or copy that profile: offer B, or a profile of the user. If it prints a path, back it up:

```bash
PROFILE_FILE='<path from cao profile show>'
PROFILE_BAK="$(mktemp "$PROFILE_FILE.bak.XXXXXXXX")" && cp "$PROFILE_FILE" "$PROFILE_BAK" && echo "$PROFILE_BAK"
```

Add only what the user chose to the front matter. If the section exists, add the key to it. Then run
`diff "$PROFILE_BAK" "$PROFILE_FILE"` and `cao profile validate "$PROFILE_FILE"`.

```yaml
claudeConfig:
  prompt_cache_ttl: 1h
  auto_compact_tokens: 200000
codexConfig:
  model_auto_compact_token_limit: 200000
```

**B. As the server default.** First [back up `settings.json`](snippets.md#back-up-settingsjson) and keep the printed path.
Then run only the lines the user chose. New launches use the value without a server restart.

```bash
cao config set server.claude_prompt_cache_ttl 1h
cao config set server.claude_auto_compact_tokens 200000
cao config set server.codex_auto_compact_tokens 200000
```

**What you should see:** for A, only your lines in the diff, and a validation without errors. For B, each value printed
back. Then run the last script of step 3 again: it must show your value, with `profile` or `server default` as you chose.

## 5. Start a test agent

This leaves the running agents alone. Ask for one OK that covers the launch and the cleanup, and say this first:

- The test sends one paid request: the profile, the folder's instructions and perhaps CAO's memory notes.
- The test agent has the rights that its profile gives, in the real folder. For Codex this can be full access. If the user
  starts the real agent with narrower rights (`--allowed-tools`), launch the test the same way, or tell the user before the OK.
- For Claude Code, CAO may add `skipDangerousModePermissionPrompt` to `~/.claude/settings.json`, as at every launch that skips permission prompts.

Make the name once. Use the same profile, provider (`codex` for Codex) and folder as the real agent:

```bash
NAME="cost-check-$(date +%Y%m%d-%H%M%S)-$$"; echo "$NAME"
cao launch --agents '<profile name>' --provider claude_code --headless --auto-approve \
  --session-name "$NAME" --working-directory "$AGENT_DIR" "Reply with the word ready. Do nothing else."
```

If a context limit is set and CAO uses tmux, read what CAO passed to the CLI. Use the names that the launch printed.
For Codex, look for `model_auto_compact_token_limit=<number>`:

```bash
SESSION='<name after "Session created:">'; WINDOW='<name after "Terminal created:">'
TTY="$(tmux display-message -p -t "=$SESSION:=$WINDOW" '#{pane_tty}')"
ps -ww -t "${TTY#/dev/}" -o args= | grep -owF -- '--autocompact <number>'
```

**What you should see:** a reply and, if you set a context limit, the flag with your number. If the flag is missing,
stop and ask the operator. If CAO doesn't use tmux, or tmux can't find the session, the context limit is **not checked**
here, for Codex too: the rule at the end of step 6 counts. If the launch fails, look in the table below.

**Clean up** after step 6, or now if the launch failed or you stop here: `cao shutdown --session '<session>'`, with the
name that this launch printed after `Session created:`. If it ended without that line, look for the exact generated name
in `cao session list`. If it is there, ask the user before you shut it down. If it isn't, shut down nothing.

## 6. The user reads the values in use

> **User step.** Ask the user to open the test session (web UI, or `tmux attach -t '=<session>'`):
>
> - Claude Code, cache time: type `/usage`. The [`Prompt cache (main)` line](https://code.claude.com/docs/en/costs#prompt-cache-statistics) names it, such as `1h TTL`. Press Esc.
> - Claude Code, context limit: type `/autocompact` with no value.
> - Codex: there is nothing to read here. Step 5 is the only check.

**What you should see:** the values from step 4. Another value means that something wins over CAO: go back to the
settings files in step 3, and ask about settings from the user's organization. If the user can't read a value, or step 5
couldn't check it for Codex, report it as **not checked** and stop before step 7, unless the user decides to go on.

## 7. Start the real agents again

A running agent keeps its old value, and `/clear` doesn't change that. **`cao shutdown --session` stops every terminal in
the session**, the supervisor and all workers. So first list them, and show the user the agents and their status:

```bash
cao session status '<session>' --workers
```

- **`No worker terminals`:** ask the user when the agent may stop. Follow steps 1 to 6 of
  [the handover](../long-running-agents.md#start-a-fresh-conversation-in-the-same-terminal). In place of `/clear`, list the
  terminals again. If there is still only one, run `cao shutdown --session '<session>'` and launch the agent the way the user
  does. With its new terminal ID, send it the handover file to read, check its next action, and let the senders resume.
- **Workers are listed:** don't shut the session down by default. Recommend to wait until it ends by itself. The other way
  is a planned restart of the whole session: only when every agent in it has written its own handover file (steps 1 to 4,
  for each terminal ID), and the user has agreed to stopping all of them. The new supervisor starts its workers again.
- **Only a worker needs the new value:** its supervisor starts a fresh worker with the handover file, and then closes the
  old one. The setting comes with that new start, and the session stays open.

**What you should see:** the new session, or the new worker in its session, and the right next action.

## 8. Undo

With the user's OK. If a value is no longer the one you set, or the profile has other new changes, ask the user first.

1. **Profile:** `cp "$PROFILE_BAK" "$PROFILE_FILE"`, with the paths from step 4.
2. **Server default:** if step 3 showed a value, set it again with `cao config set`. If it showed `null`, remove the
   key with the block below. Name only keys that you set, without `server.`. No server restart is needed.
3. Start the changed agents again, as in step 7.
4. `skipDangerousModePermissionPrompt` in `~/.claude/settings.json` stays: it can have been there before the test.

```bash
"$CAO_PY" - '<key you set>' '<another key you set>' <<'PY'
import sys
from cli_agent_orchestrator.services.settings_service import _mutate
_mutate(lambda data: any([data.get("server", {}).pop(key, None) is not None for key in sys.argv[1:]]))
PY
```

**What you should see:** the scripts of step 3 print the values from before. If a server default is still wrong, use the
backup from step 4 with [the whole-file Undo](snippets.md#back-up-settingsjson); that one needs a server stop.

## Symptom → fix

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `prompt_cache_ttl requires Claude Code 2.1.242 or later` (`auto_compact_tokens`: `2.1.221`) | Old CLI in the agent's shell | The user updates Claude Code, or undo step 4 |
| `… is overridden by … in the launch pane` | That switch is on in the shell | The user removes the switch, or undo step 4 |
| `Could not read the Claude Code version in the launch pane` | `claude` isn't on that shell's `PATH` | The user makes `claude --version` work there |

## FAQ

- **What leaves this machine?** The test prompt with its context, and the handover messages to the real agents.
- **Did it help?** Compare the same agent and model over several usual days before and after: the misses in `/usage`, and
  the provider's bill. That can't prove the cause, because the work changes too. Fewer misses alone are not a lower bill.

## Report to the user

Say what you recommended and why, what you changed and where, what was read back in step 6 and what is not checked,
which agents still run with the old value, where the backups are, and how to undo. After a CLI update, repeat steps 5 and 6.
If a timer or a flow wakes an agent, add that a [check for news first](../flows.md#run-only-when-there-is-news) saves whole turns.
