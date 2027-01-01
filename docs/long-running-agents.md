# Lower the cost of long-running agents

Ask your agent to do this for you: "Run `cao setup show lower-cost` and follow it."
The [setup guide](setup/lower-cost.md) recommends settings, asks before each change and checks the result.

Supervisors and watchers can cost the most when they take many turns in the
same growing conversation. Each turn can add earlier messages and tool
results to the input bill again. A routine check that wakes the agent starts
another turn even when there is nothing to do. Our
[blog post](https://awslabs.github.io/cli-agent-orchestrator/blog/2026/12/31/long-running-agents-cost)
shows what these steps did for one team, and what they have not proven.

## Keep context ready for an hour

With a Claude subscription, Claude Code already requests an hour for the
main conversation within your plan's included usage.
[Which cache time each request gets](https://code.claude.com/docs/en/prompt-caching#which-ttl-each-request-gets)

Each model has its own cache. After a model switch, the next request finds nothing in
the new model's cache, so it processes the whole conversation again and writes it to that cache.
[Switching models](https://code.claude.com/docs/en/prompt-caching#switching-models)

On usage-based billing, a longer cache write costs more. Choose `1h` when the
same conversation often resumes after five minutes and before an hour. Choose
`5m` for short-lived workers or when turns usually come within five minutes or
at least an hour apart.

For Claude Code 2.1.242 or later, add this to the profile's front matter. It
applies to the main conversation on the next launch.

```yaml
claudeConfig:
  prompt_cache_ttl: 1h
```

For a server default, run `cao config set server.claude_prompt_cache_ttl 1h`.
It reaches every new Claude agent whose profile has no value of its own.
[Server settings](configuration.md#server-server)

A Claude Code settings file can win over CAO's value, and a running agent keeps its old value.
The [setup guide](setup/lower-cost.md#6-the-user-reads-the-values-in-use) shows how to read the value in use.
Before you restart an agent, run `cao session status '<session>' --workers`: `cao shutdown --session` stops every
terminal in the session, the supervisor and all workers. [How to restart safely](setup/lower-cost.md#7-start-the-real-agents-again)

## Wake an agent only when there is news

Check for changes before each scheduled launch or input to an existing terminal. [Flow and timer example](flows.md#run-only-when-there-is-news)

## Start a fresh conversation in the same terminal

1. Pause the timer and other senders. Let the current turn finish and all
   expected worker replies arrive. Keep senders paused until the handover is
   loaded into the fresh conversation.
2. Find the session name and its first terminal ID with `cao session list`.
   Replace these example values with yours.

   ```bash
   session='cao-example'
   terminal_id='<terminal-id>'
   ```

   For a worker's terminal ID, run `cao session status "$session" --workers --json`.
   Check the inbox before saving the handover. This prints IDs and statuses only. Use a bearer header if your server
   requires one. [API authentication](configuration.md#auth-auth--env-var-only)

   ```bash
   api_url="http://${CAO_API_HOST:-127.0.0.1}:${CAO_API_PORT:-9889}"
   show='import json, sys; print([(m["id"], m["status"]) for m in json.load(sys.stdin)])'
   curl -fsS "$api_url/terminals/$terminal_id/inbox/messages?order=desc&limit=5" | python3 -c "$show"
   curl -fsS "$api_url/terminals/$terminal_id/inbox/messages?status=pending&limit=1" | python3 -c "$show"
   ```

   If either request fails, resolve the error before continuing. Let the agent
   finish pending work. When the pending query returns `[]` and the pane is
   ready, note the latest message ID.
3. Ask for a handover through CAO, then read the file yourself. CAO can prepend
   memory notes to its first send to a terminal, including after a restart.
   Send the handover request before any slash command so the notes go with the request.
   The fresh conversation doesn't get them again, so ask for any it needs in the handover.
   Replace `/absolute/path/handover.md` with your own absolute path.

   ```bash
   cao session send "$session" "Save the goal, open work, blockers, and next action to /absolute/path/handover.md" --terminal "$terminal_id"
   ```

4. Repeat the inbox checks. If a new message arrived or one is pending,
   let the agent finish the work and repeat steps 2–4. Check for an empty,
   ready input box before resetting.
5. Send `/clear` to start a fresh conversation in Claude Code or Codex. The
   CLI checks for `idle` or `completed` in a separate request before dispatch.

   ```bash
   cao session send "$session" "/clear" --terminal "$terminal_id" --async
   ```

   Check the pane for a fresh conversation in the same terminal. If the
   command did not run, repeat step 4 before entering it in the provider UI.
   [Claude Code commands](https://code.claude.com/docs/en/commands) · [Codex commands](https://developers.openai.com/codex/cli/slash-commands)
6. Wait until `cao session status "$session" --terminal "$terminal_id"` reports
   `idle` or `completed`. Ask the agent to read the handover by absolute path
   and confirm the next action. Then resume the timer and other senders.

Use `/resume` to reopen the previous conversation or `/compact` to keep a
summary of the current conversation.

## Limit how much context the agent carries

On Claude Code 2.1.221 or later, set `claudeConfig.auto_compact_tokens` to
at least 100,000 tokens. Codex accepts any positive integer in
`codexConfig.model_auto_compact_token_limit`. [Profile reference](agent-profile.md#cache-lifetime-and-compaction)

```yaml
claudeConfig:
  auto_compact_tokens: 200000
```

Use `server.claude_auto_compact_tokens` or `server.codex_auto_compact_tokens`
for a server default. If the profile and server leave the limit unset, the
provider uses its own.

The provider summarizes older context to reduce the input on later turns.
Compaction can use tokens itself. The summary can omit details such as old tool
results or a decision. Save those details in a file.
