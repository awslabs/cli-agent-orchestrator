# MartLLM Media Example

An agent profile that wires the [MartLLM](https://martllm.com/docs/mcp?ref=agent:cli-agent-orchestrator)
MCP server into a CAO terminal through the profile's `mcpServers` remote-URL
mechanism. The agent makes pictures, short videos, music and voiceovers from a
written brief, and hands back links with what each cost. A supervisor can use it
for the media part of a larger job, such as the demo clip for a landing page
another worker is building.

[`magic-hour-media/`](../magic-hour-media/README.md) shows a worker that has to
stay inside its credits by following instructions. CAO cannot block individual
MCP tools, so this example adds a limit the server enforces on each request that
carries it: the worker prices each request with `quote` first, and its
instructions tell it to send the budget as `max_cost` on every spending call.
The server refuses such a request if it could cost more, before it spends
anything. Whether the agent sends `max_cost`, and with what value, still depends
on its instructions.

## How It Works

MartLLM's server accepts an API key as a bearer token, which suits a profile
that runs without a browser sign-in:

```yaml
mcpServers:
  martllm:
    type: http
    url: https://api.martllm.com/mcp
    headers:
      Authorization: Bearer ${MARTLLM_API_KEY}
```

The profile pins `provider: claude_code` because it is an HTTP-capable provider.
`grok_cli` and `mcode` read the `headers` field explicitly and work too; swap
the `provider` key or pass `--provider` at launch.

**The key never goes in the profile.** `${MARTLLM_API_KEY}` is resolved by CAO's
own managed environment (`cao env set`, or `--env` at install time) when the
profile is loaded, so the committed markdown carries a placeholder and not a
secret.

The profile also keeps `cao-mcp-server` configured so supervisors can reach the
agent through `handoff`/`assign`. It works standalone and inside a fleet.

## Setup

You need:

- The `claude` CLI installed and signed in, because the profile pins
  `provider: claude_code` (or another HTTP-capable provider, as above).
- A MartLLM API key: [sign up or sign in](https://martllm.com/signup?ref=agent:cli-agent-orchestrator&next=/dashboard/keys)
  and the page opens API keys next. The account needs a balance.

Then:

```bash
# 1. Install the profile, writing the key to the managed env file
cao install examples/integrations/martllm-media/martllm_producer.md \
  --env MARTLLM_API_KEY=your-martllm-api-key

# 2. Launch it
cao launch --agents martllm_producer
```

To rotate the key later, use `cao env set MARTLLM_API_KEY new-value`. There is no
need to reinstall or edit the profile.

Send these one at a time. The first spends nothing. The other two each name a
budget, which the profile tells the agent to send as `max_cost`, so the server
refuses either request if it could cost more:

```text
Which video models can make a 5 second 720p clip, and what does each cost? Do not make anything.
```

```text
Make one square product picture of a blue water bottle on a kitchen counter. Budget $0.10, then stop.
```

Replace `<picture link>` with the link from the second reply, or with a public
link to your own picture:

```text
Turn this picture into one 5 second clip with a slow push in, budget $0.50: <picture link>
```

Source pictures, video and audio must be public links. On `claude_code` the
`reviewer` role has no tool that can send a local file, so the profile tells the
agent to ask for a link instead. On providers with prompt-only enforcement, such
as `mcode`, the shell stays available and only the profile's instructions stop an
upload.

## Tools

The profile uses these. Every spending tool takes `max_cost` in US dollars.

| Tools | What they do | Spends |
| --- | --- | --- |
| `balance` | What can be spent now, and what is held for running jobs | No |
| `list_models`, `get_model` | Find a model and read its price and options | No |
| `quote` | Price a request without making anything | No |
| `generate_image`, `edit_image` | Make or change a picture | Yes |
| `start_video`, `image_to_video` | Start a video | Yes, when it is made |
| `start_music` | Start a track | Yes, when it is made |
| `make_speech` | Read text aloud | Yes |
| `wait_job`, `get_job` | Wait up to 50 seconds for a job, or read it | No |

A failed request costs nothing. `start_video`, `image_to_video` and `start_music`
take an `idempotency_key`, so a retry with the same key never starts or pays for a
second video or track. When `image_to_video` makes the picture itself (no
`image_url`), a retry makes that picture again; pass the first reply's picture
link as `image_url` to avoid it. `wait_job` can be called again with the same ID
after it returns `done: false`, at no cost.

The server has more tools than these, for ad accounts, publishing and saving to
connected apps, stored secrets and an ad studio. The profile tells the agent not
to call them unless the user asks. The full list is in the
[MartLLM MCP guide](https://martllm.com/docs/mcp?ref=agent:cli-agent-orchestrator).

## If the key is missing or wrong

CAO only replaces a `${VAR}` that has a value, so an unset `MARTLLM_API_KEY`
leaves the placeholder text in place rather than failing at load time, and the
server receives that text as the key. MartLLM refuses a wrong key when the
session opens (`401 invalid_api_key`), so the `martllm` tools do not show up at
all. If the agent says it has no media tools, check `cao env list` first (it
prints values, so do not paste its output).

## Clean up

```bash
# Remove the stored key from CAO's managed env file
cao env unset MARTLLM_API_KEY

# Remove the installed profile from the local agent store
cao profile remove martllm_producer
```

`cao install` also writes a context copy of the profile and prints its path
(`Context file: ~/.aws/cli-agent-orchestrator/agent-context/martllm_producer.md`,
or under `$CAO_HOME_DIR` if you set it). `cao profile remove` does not delete it,
so remove that file by hand. It holds the profile text, not the key. You can also
delete the key at martllm.com under Dashboard > Keys.

## Data flow

Prompts and source links go to `api.martllm.com`, a third-party service, and on
to the model vendor that makes the media. They are tied to your account. Do not put
secrets or private repository content in a prompt. Only use pictures, voices and
video of people who agreed to it.

## Notes

- The profile uses `role: reviewer`, whose native tool defaults are read-only.
  Adding the `martllm` MCP server re-introduces network egress that the role's
  defaults exclude. The profile's constraints are prompt-level guidance rather
  than an enforced boundary.
- `max_cost` is enforced by the server only on a request that carries it. The
  profile tells the agent to send it every time; use a key from an account whose
  balance you are comfortable giving a worker.
- `max_cost` caps one request, not a whole brief. For a brief with several
  items, the profile tells the agent to treat its budget as the total and split
  it across the requests, or ask before it spends.
