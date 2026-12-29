# Lower the cost of long-running agents

Supervisors and watchers can cost the most when they take many turns in the
same growing conversation. Each turn can add earlier messages and tool
results to the input bill again. A routine check that wakes the agent starts
another turn even when there is nothing to do.

## Keep context ready for an hour

Use Claude Code's one-hour prompt cache when the same conversation often
resumes after the five-minute cache expires and before an hour has passed.
The longer cache costs more to write. Choose `5m` for short-lived workers or
turns that usually come within five minutes or at least an hour apart. Cache
hits also need a matching prompt prefix.

For Claude Code 2.1.242 or later, add this to the profile's front matter. It
applies to the main conversation on the next launch.

```yaml
claudeConfig:
  prompt_cache_ttl: 1h
```

For a server default, put `"claude_prompt_cache_ttl": "1h"` in the `server`
object in `settings.json`. The profile takes precedence. [Server settings](configuration.md#server-server)

## Wake an agent only when there is news

Check for changes before each scheduled launch or input to an existing terminal. [Flow and timer example](flows.md#run-only-when-there-is-news)

## Start a fresh conversation in the same terminal

1. Pause the timer. Let the current turn and expected worker replies finish.
2. Ask the agent to save the goal, open work, blockers, and next action in a
   handover file. Verify the file and wait for an empty, ready input box.
3. Send `/clear` for Claude Code or `/new` for Codex as the `message` query
   parameter of `POST /terminals/{terminal_id}/input`. Success confirms dispatch.
   Check the pane for a fresh conversation in the same terminal. If needed,
   run the command in the provider UI. [Claude Code commands](https://code.claude.com/docs/en/commands) · [Codex commands](https://developers.openai.com/codex/cli/slash-commands)
4. Ask the agent to read the handover by absolute path and confirm the next
   action. Then resume the timer.

Use `/compact` in either provider to keep a summary of the conversation.

## Limit how much context the agent carries

Set `claudeConfig.auto_compact_tokens` for Claude Code or
`codexConfig.model_auto_compact_token_limit` for Codex. The provider summarizes
older context at the limit. This can reduce input tokens on later turns, and
compaction can use tokens itself. The summary can omit details such as old tool
results or a decision. Save those details in a file. [Profile reference](agent-profile.md#cache-lifetime-and-compaction)
