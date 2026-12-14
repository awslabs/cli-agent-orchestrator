# Scheduled Flow Example

A one-file flow that asks an agent a question every morning at 7:30.

## What it shows

A flow is a Markdown file. Its frontmatter sets the name, a cron `schedule`
and the `agent_profile` to run. The body is the prompt.

```yaml
---
name: morning-trivia
schedule: "30 7 * * *"
agent_profile: developer
---

What is the capital of France?
```

## Needs

- The built-in `developer` profile: `cao install developer`.
- `cao-server` running when the schedule fires.

## Run

```bash
# 1. Start the server
cao-server

# 2. In another terminal, add the flow
cao schedule add examples/basics/scheduled-flow/morning-trivia.md

# 3. See its schedule and status
cao schedule list

# 4. Run it now instead of waiting for 7:30
cao schedule run morning-trivia

# 5. Watch it work
tmux list-sessions
tmux attach -t <session-name>
```

## Clean up

```bash
cao shutdown --session <session-name>
cao schedule remove morning-trivia
```

## See also

- [`docs/flows.md`](../../../docs/flows.md): the full flow reference.
- [`workflow/`](../workflow/README.md): a multi-step workflow with
  parameters and a script.
