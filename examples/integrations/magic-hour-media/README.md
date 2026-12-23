# Magic Hour Media Example

An agent profile that wires the [Magic Hour](https://magichour.ai) MCP server
into a CAO terminal through the profile's `mcpServers` remote-URL mechanism. The
agent makes images, short video clips and voiceovers from a written brief, and
hands back download links. A supervisor can use it for the media part of a larger
job, such as the demo clip for a landing page another worker is building.

Every generation spends Magic Hour credits, so this example also shows a worker
that has to stay inside a budget and avoid paying twice.

## How It Works

CAO agent profiles support remote MCP servers directly. Magic Hour's server
accepts an API key as a bearer token, which suits a profile that runs without a
browser sign-in:

```yaml
mcpServers:
  magic-hour:
    type: http
    url: https://mcp.magichour.ai/?profile=core
    headers:
      Authorization: Bearer ${MAGIC_HOUR_API_KEY}
```

`?profile=core` loads 18 tools. Without it the server lists all of its tools,
which takes much more of the agent's context.

The profile pins `provider: claude_code` because it is an HTTP-capable provider.
`grok_cli` and `mcode` read the `headers` field explicitly and work too; swap
the `provider` key or pass `--provider` at launch.

**The key never goes in the profile.** `${MAGIC_HOUR_API_KEY}` is resolved by
CAO's own managed environment (`cao env set`, or `--env` at install time) when
the profile is loaded, so the committed markdown carries a placeholder and not a
secret.

The profile also keeps `cao-mcp-server` configured so supervisors can reach the
agent through `handoff`/`assign`. It works standalone and inside a fleet.

## Setup

You need:

- The `claude` CLI installed and signed in, because the profile pins
  `provider: claude_code` (or another HTTP-capable provider, as above).
- A Magic Hour API key from [magichour.ai/developer](https://magichour.ai/developer).

Then:

```bash
# 1. Install the profile, writing the key to the managed env file
cao install examples/integrations/magic-hour-media/magic_hour_producer.md \
  --env MAGIC_HOUR_API_KEY=your-magic-hour-api-key

# 2. Launch it
cao launch --agents magic_hour_producer
```

To rotate the key later, use `cao env set MAGIC_HOUR_API_KEY new-value`. There is
no need to reinstall or edit the profile.

Send these one at a time. The first spends nothing, and the other two each spend
credits:

```text
How many Magic Hour credits do I have? Do not create anything.
```

```text
Make one square product image of a blue water bottle on a kitchen counter, then stop.
```

Replace `<image link>` with the download link from the second reply, or with a
public link to your own image:

```text
Turn this image into one 5 second clip with a slow push in: <image link>
```

Source images, video and audio must be public links. On `claude_code` the
`reviewer` role has no tool that can send a local file, so the profile tells the
agent to ask for a link instead. On providers with prompt-only enforcement, such
as `mcode`, the shell stays available and only the profile's instructions stop an
upload.

## Tools

| Tools | What they do | Credits |
| --- | --- | --- |
| `get_account_info`, `list_saved_items`, `voices_list` | Read the balance and plan, saved items, and voices | None |
| `ping` | Check that the server responds | None |
| `get_upload_urls` | Get an upload address for a local file. The profile tells the agent not to use it | None |
| `generate_image`, `edit_image` | Make or edit an image | Yes |
| `create_video_from_text`, `create_video_from_image` | Make a clip | Yes |
| `create_lip_sync_video`, `translate_video`, `swap_face_in_video` | Change an existing video | Yes |
| `ai_voice_generator_create_audio` | Read text aloud | Yes |
| `wait_for_image_project`, `wait_for_video_project`, `wait_for_audio_project` | Wait for a result and return its download link | None |

Each create tool returns a project ID right away. The matching wait tool can be
called again with that ID after a timeout, at no extra cost.

The server also has `create_credit_checkout`, which returns a link for buying
credits, and `send_feedback`. The profile tells the agent not to use either
unless the user asks. The full tool list is in the
[Magic Hour MCP guide](https://docs.magichour.ai/integration/model-context-protocol).

## If the key is missing or wrong

CAO resolves `${VAR}` with `Template.safe_substitute`, so an unset
`MAGIC_HOUR_API_KEY` leaves the placeholder text in place rather than failing at
load time, and the server receives that text as the key. The server still
connects and lists its tools in that case, and only the tool calls fail with
401. If the agent reports authentication errors, check `cao env list` first (it
prints values, so do not paste its output).

## Clean up

```bash
# Remove the stored key from CAO's managed env file
cao env unset MAGIC_HOUR_API_KEY

# Remove the installed profile from the local agent store
cao profile remove magic_hour_producer
```

`cao install` also writes a context copy of the profile and prints its path
(`Context file: ~/.aws/cli-agent-orchestrator/agent-context/magic_hour_producer_<id>.md`,
or under `$CAO_HOME_DIR` if you set it). `cao profile remove` does not delete
it, so remove that file by hand. It holds the profile text, not the key. You can
also delete the key at [magichour.ai/developer](https://magichour.ai/developer).

## Data flow

Prompts and source links go to `mcp.magichour.ai`, a third-party
service, and are tied to your account. Do not put secrets or private repository
content in a prompt. Only use pictures, voices and video of people who agreed to
it.

## Notes

- The profile uses `role: reviewer`, whose native tool defaults are read-only.
  Adding the `magic-hour` MCP server re-introduces network egress that the role's
  defaults exclude. The profile's constraints are prompt-level guidance rather
  than an enforced boundary.
- CAO cannot block individual MCP tools, so the profile's instructions are the
  only barrier between the agent and the tools that spend credits. Use a key from
  an account whose balance you are comfortable giving a worker.
