---
feature: lower-cost
title: Set up a cache time and a context limit to lower the cost of your agents
applies_to: cao config list with server.claude_prompt_cache_ttl, server.claude_auto_compact_tokens and server.codex_auto_compact_tokens; cao profile show and validate; cao launch --headless --working-directory
user_steps: [7]
consent_before: [1, 2, 5, 6, 8, 9, 10]
touches: [settings.json, an agent profile, a short test session, running agents when they are started again]
undo: true
---

# Lower the cost of your agents: a runbook an agent can follow

Ask your agent to "lower the cost of my agents". It finds out what applies to you, recommends a
cache time and a context limit, or no change, and checks the values that are really in use.

**Why a runbook.** `cao config set` can succeed while nothing changes for your agents:

- an old Claude Code, or a switch such as `DISABLE_PROMPT_CACHING` in the shell: the setting is
  saved, and the **next launch fails**, perhaps at night in a scheduled flow;
- a Claude Code settings file whose `env` block sets the same thing: it wins, and CAO doesn't check it;
- an agent that is already running: it keeps the old value until it is started again;
- a profile with its own value: it wins over the server default;
- an old CAO: it stores the setting and ignores it.

For what the settings do, see [Lower the cost of long-running agents](../long-running-agents.md) and
[Cache lifetime and compaction](../agent-profile.md#cache-lifetime-and-compaction).

## Before you start

- **"Change nothing" is a valid result.** Step 4 says when. Don't promise a saving: you can't see the bill.
- **You need a CAO build with the three settings.** Step 2 checks for them. The version number can't tell you.
- **CAO sets these for Claude Code and Codex only.** For Codex there is a context limit and no cache time.
- **Prerequisites:** a running `cao-server`, and a logged-in Claude Code or Codex. macOS or Linux.

### Rules for the agent

The operator is the person responsible for the server and its launch environment. The user is the
person the agent works for. They may be the same person.

1. **Stop at the first failed check** and report it. Don't guess past a refusal.
2. **Ask for the user's explicit OK before** each settings or profile write, each launch, and each
   stop or restart: steps 1, 2, 5, 6, 8, 9 and 10. Step 6 sends one small paid request.
3. **Never print secrets.** No bare `env` or `printenv`, and never print a settings file or a profile.
4. **Ask one question at a time.** Don't ask again for something you already have.
5. **Don't stop the session you run in.** The user starts that one again.

> **User step.** Marks a step you hand to the user. Wait for them to say it's done.

## The steps at a glance

1. Back up.
2. Preflight: find the server, probe the build.
3. Find out what applies.
4. Recommend, and let the user decide.
5. Write the setting.
6. Start a test agent.
7. The user reads the values in use.
8. Start the real agents again.
9. Offer to wake agents only when there is news.
10. Undo, if needed.

## 1. Back up

Follow [Back up `settings.json`](snippets.md#back-up-settingsjson). Keep the printed path for step 10.

**What you should see:** a `backup:` or `absence marker:` path.

## 2. Preflight

Follow [Find the server's Python](snippets.md#find-the-servers-python). It sets `CAO_PY` and `PID`.
If your shell drops variables between commands, set them again before each block. Then:

```bash
cao config list | grep -E '^server\.(claude_prompt_cache_ttl|claude_auto_compact_tokens|codex_auto_compact_tokens) = '
"$CAO_PY" - "$(LC_ALL=C ps -o lstart= -p "$PID")" <<'PY'
import importlib.metadata, sys, time
installed = importlib.metadata.distribution("cli-agent-orchestrator")._path.stat().st_mtime
started = time.mktime(time.strptime(sys.argv[1].strip(), "%a %b %d %H:%M:%S %Y"))
print("server runs the installed build" if started > installed else "server is older than the installed build")
PY
```

**What you should see:** three lines, each with `null` or a value, then `server runs the installed build`.
Write down the three values for step 10. Ignore a warning about `max_recall_body_chars`.

- Fewer than three lines: this CAO is too old. Report it and stop. [Updating CAO](../updating.md) is the user's choice.
- `server is older than the installed build`: with the user's OK,
  [restart the server](snippets.md#restart-the-server-and-wait-for-health).
- CAO runs from a source checkout: ask if the server was restarted after the last code update.

## 3. Find out what applies

Run `cao session list` and `cao schedule list`, and `claude --version` or `codex --version` for the CLIs in use.
Then ask the user, one question at a time:

1. How do you pay for this CLI: a subscription, or by usage (an API key or a cloud provider)?
2. Which agents stay open for hours or days, and in which folder does each work?
3. What wakes each of them, and how long is it usually quiet in between?

If the user doesn't know an answer, say so in step 4 and don't guess. For each folder, look at what counts today.
The script prints these settings and variable names only:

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
names = {"CLAUDE_CODE_PROMPT_CACHE_TTL", "FORCE_PROMPT_CACHING_5M", "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
         "DISABLE_AUTO_COMPACT", "DISABLE_COMPACT", "DISABLE_PROMPT_CACHING", "DISABLE_PROMPT_CACHING_FABLE",
         "DISABLE_PROMPT_CACHING_HAIKU", "DISABLE_PROMPT_CACHING_OPUS", "DISABLE_PROMPT_CACHING_SONNET"}
folder = Path(sys.argv[1])
for file in (Path.home() / ".claude/settings.json", folder / ".claude/settings.json",
             folder / ".claude/settings.local.json", Path("/etc/claude-code/managed-settings.json"),
             Path("/Library/Application Support/ClaudeCode/managed-settings.json")):
    if file.is_file():
        data = json.loads(file.read_text(encoding="utf-8"))
        found = sorted(names & set(data.get("env") or {}))
        found += ["autoCompactEnabled=false"] if data.get("autoCompactEnabled") is False else []
        print(f"{file}: {', '.join(found) or 'nothing that wins over CAO'}")
PY
```

**What you should see:** three lines for each profile, then one line for each Claude Code settings file that
exists. If a file lists a name, CAO's value for that setting may not count. Tell the user, and let them decide
about their file first. An organization can also set these where the script can't look; step 7 finds that.

## 4. Recommend, and let the user decide

**Cache time (Claude Code).** After a pause longer than the cache time, the next request writes the whole
conversation to the cache again. An hour covers longer pauses, but each cache write costs more.
With an hour, Claude Code can also [summarize a long conversation](https://code.claude.com/docs/en/settings-reference#idlecompaction) that stays idle for about an hour.
[Which cache time each request gets](https://code.claude.com/docs/en/prompt-caching#which-ttl-each-request-gets)

| What you found | Recommend |
| --- | --- |
| A Claude subscription, within the plan's usage | Leave it: the main conversation already gets an hour |
| Billed by usage, and the same conversation often wakes after 5 to 60 quiet minutes | `1h` in that agent's profile |
| Quiet for less than 5 minutes, or for more than an hour | Leave it: the longer time isn't used |
| A short worker, or an agent that a flow starts fresh each time | Leave it, or `5m` if the server default is `1h` |

Usage credits beyond a subscription's plan count as billed by usage. On Amazon Bedrock, check that the
[model supports one hour](https://docs.aws.amazon.com/bedrock/latest/userguide/prompt-caching.html#prompt-caching-models).

**Context limit.** The CLI summarizes the conversation when it reaches the limit, so later requests are smaller.
The summary can lose details, and making it is a large request too. A low limit can fill up again soon.
Claude Code already picks [a limit for each model](https://code.claude.com/docs/en/model-config#default-auto-compact-thresholds),
and so does Codex.

- Leave it for short workers, and when nobody has a reason for another number.
- For an agent that stays open for days and keeps what matters in files, offer a lower limit, for example
  `200000`. Claude Code needs at least `100000`. A limit above the model's own window has no effect.

**Where it goes.** Use the **profile** if it is for some agents: only agents with that profile get it. Use the
**server default** only if it fits every agent of that CLI, short workers included: each one without a value in
its profile gets it. With an old Claude Code, a server default stops every Claude launch.

**Check:** the user has chosen a value, or "leave it", for each agent. If nothing changes, skip to step 9.

## 5. Write the setting

An explicit cache time needs Claude Code 2.1.242 or later, and a context limit 2.1.221 or later. If the version
from step 3 is older, stop: the user updates it first. With the user's OK, do A or B.

**A. In a profile.** Run `cao profile show '<profile name>' | head -1`. If it ends in `(built-in/provider)`, first run
`cao install '<profile name>' --provider claude_code` (or `codex`). That makes a copy that CAO uses from now
on; later changes to the original don't reach it. Run `show` again for the path, and back the file up:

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

**B. As the server default.** Run only the lines the user chose. New launches use the value without a server restart.

```bash
cao config set server.claude_prompt_cache_ttl 1h
cao config set server.claude_auto_compact_tokens 200000
cao config set server.codex_auto_compact_tokens 200000
```

**What you should see:** for A, only your lines in the diff, and a validation without errors. For B, each value printed
back. Then run the script of step 3 again: it must show your value, with `profile` or `server default` as you chose.

## 6. Start a test agent

This leaves the running agents alone. With the user's OK, use the same profile, provider (`codex` for Codex) and folder as the real agent:

```bash
cao launch --agents '<profile name>' --provider claude_code --headless --auto-approve \
  --session-name cost-check --working-directory "$AGENT_DIR" "Reply with the word ready. Do nothing else."
```

If a context limit is set and CAO uses tmux, read what CAO passed to the CLI:

```bash
TTY="$(tmux display-message -p -t cao-cost-check '#{pane_tty}')"
ps -t "${TTY#/dev/}" -o args= | grep -oE -- '--autocompact [0-9]+|model_auto_compact[a-z_]+=[0-9]+'
```

**What you should see:** a reply, and the number you set. No number means that the server didn't use the setting:
stop, and ask the operator if the server uses another CAO home (`CAO_HOME_DIR`). If the launch fails, look in the table
below, and run `cao shutdown --session cao-cost-check` before you try again: the failed session stays.

## 7. The user reads the values in use

> **User step.** Ask the user to open the `cao-cost-check` session (web UI, or `tmux attach -t cao-cost-check`):
>
> - Claude Code, cache time: type `/usage`. The `Prompt cache (main)` line names the time in use, such as `1h TTL`.
>   The line needs Claude Code 2.1.251 or later. Press Esc.
> - Claude Code, context limit: type `/autocompact` with no value.
> - Codex: there is nothing to read here. Step 6 is the check.

**What you should see:** the values from step 5. Another value means that something wins over CAO: go back to the
settings files in step 3, and ask about settings from the user's organization. If the user can't read a value, report
it as **not checked**. Then run `cao shutdown --session cao-cost-check`.

## 8. Start the real agents again

A running agent keeps its old value, and `/clear` doesn't change that. For each one, ask the user when it may stop. First
save its work with [the handover steps](../long-running-agents.md#start-a-fresh-conversation-in-the-same-terminal), steps 1 to 4.
Then run `cao shutdown --session '<session>'`, and launch it the way the user launches it, so that nothing else changes.

**What you should see:** the new session in `cao session list`, and the agent repeats its next action from the handover
file. Tell the user which agents still run with the old value.

## 9. Offer to wake agents only when there is news

Offer this only if a timer or a flow wakes an agent (step 3). A small script looks for news first, and the agent isn't
started or messaged when there is none. With the user's OK, follow
[Run only when there is news](../flows.md#run-only-when-there-is-news).

**Check:** one run without news starts no turn, and one run with news does.

## 10. Undo

With the user's OK, newest change first. No server restart is needed for these.

1. **Wake check:** restore the timer or the flow as it was. `cao schedule disable '<flow name>'` stops a flow.
2. **Profile:** `cp "$PROFILE_BAK" "$PROFILE_FILE"`, with the paths from step 5. If step 5 made the copy, use
   `cao profile remove '<profile name>'` instead.
3. **Server default:** if step 2 showed a value, set it again with `cao config set`. If it showed `null`, remove the
   key with the block below. Name only the keys that you set.
4. Start the changed agents again, as in step 8.

```bash
"$CAO_PY" - claude_prompt_cache_ttl claude_auto_compact_tokens codex_auto_compact_tokens <<'PY'
import sys
from cli_agent_orchestrator.services.settings_service import _mutate
_mutate(lambda data: any([data.get("server", {}).pop(key, None) is not None for key in sys.argv[1:]]))
PY
```

**What you should see:** the first command of step 2 prints the values you wrote down there. If it doesn't, use the backup from
step 1 with [the whole-file Undo](snippets.md#back-up-settingsjson); that one needs a server stop.

## Symptom → fix

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `prompt_cache_ttl requires Claude Code 2.1.242 or later` (`auto_compact_tokens`: `2.1.221`) | Old CLI in the agent's shell | The user updates Claude Code, or undo step 5 |
| `… is overridden by … in the launch pane` | That switch is on in the shell | The user removes the switch, or undo step 5 |
| `Could not read the Claude Code version in the launch pane` | `claude` isn't on that shell's `PATH` | The user makes `claude --version` work there |
| `must be '5m', '1h', or null`, or `must be an integer of at least` | A value CAO doesn't accept | Use an accepted value. Nothing was written |

## FAQ

**Can the agent do the whole thing?** Everything except step 7, and the OKs. Only the test prompt leaves this machine.

**Did it help?** The user can compare the same agent on the same model, over several usual days before and after:
the misses in Claude Code's `/usage`, and the provider's bill. That can't prove the cause: the work, the model and
the CLI version change too. Fewer cache misses alone are not a lower bill.

## Report to the user

Say what you recommended and why, what you changed and where, which values were read back in step 7, what is not
checked, which agents still need a new start, and how to undo. After an update of the CLI, repeat steps 6 and 7.
