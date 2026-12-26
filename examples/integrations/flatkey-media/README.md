# Flatkey Media Example

An agent profile that wires the [Flatkey](https://flatkey.ai/mcp) MCP server
into a CAO terminal through the profile's `mcpServers` remote-URL mechanism. The
agent makes images and short video clips from a written brief and hands back the
links.

Every image and clip costs money, and CAO cannot block individual MCP tools. So
this example puts the budget on the key and not in the prompt. The key has its
own spending limit and its own list of allowed models. The server checks both,
and none of the agent's tools can change them.
[`magic-hour-media/`](../magic-hour-media/README.md) shows a similar worker whose
budget is kept by its instructions.

## How It Works

CAO agent profiles support remote MCP servers directly. Flatkey's server accepts
an API key as a bearer token, which suits a profile that runs without a browser
sign-in:

```yaml
mcpServers:
  flatkey:
    type: http
    url: https://console.flatkey.ai/mcp
    headers:
      Authorization: Bearer ${FLATKEY_API_KEY}
```

The profile pins `provider: claude_code` because it is an HTTP-capable provider.
`grok_cli` and `mcode` read the `headers` field explicitly and work too; swap
the `provider` key or pass `--provider` at launch.

**The key never goes in the profile.** `${FLATKEY_API_KEY}` is resolved by CAO's
own managed environment (`cao env set`, or `--env` at install time) when the
profile is loaded, so the committed markdown carries a placeholder and not a
secret.

The profile also keeps `cao-mcp-server` configured so supervisors can reach the
agent through `handoff`/`assign`. A clip takes a few minutes, so a supervisor
that uses `assign` can go on working in the meantime.

## Setup

You need:

- The `claude` CLI installed and signed in, because the profile pins
  `provider: claude_code` (or another HTTP-capable provider, as above).
- A Flatkey account with a balance. Images and clips are paid from it.

First make a key for this worker and limit it. You set the limits after the key
exists:

1. Open [console.flatkey.ai/keys](https://console.flatkey.ai/keys) and create an
   API key.
2. Open the menu of that key and choose **Edit**.
3. Turn off **Unlimited Quota** and set **Quota (USD)** to the amount that this
   worker may spend, for example `5`.
4. Optional: turn on **Enable model allowlist** and choose the models, for
   example `seedream-5-0` for images and `seedance-2.0-mini` for clips.
5. Save the changes and copy the key.

Then:

```bash
# 1. Install the profile, writing the key to the managed env file
cao install examples/integrations/flatkey-media/flatkey_producer.md \
  --env FLATKEY_API_KEY=your-flatkey-api-key

# 2. Launch it
cao launch --agents flatkey_producer
```

To rotate the key later, use `cao env set FLATKEY_API_KEY new-value`. There is no
need to reinstall or edit the profile.

Send these one at a time. The first spends nothing, and the other two each cost
money:

```text
Which image and video models can I use, and what is the balance? Do not create anything.
```

```text
Make one square product image of a blue water bottle on a kitchen counter, then stop.
```

Replace `<image link>` with the link from the second reply, or with a public link
to your own image:

```text
Turn this image into one 5 second clip with a slow push in: <image link>
```

Source images and video must be public `https` links. On `claude_code` the
`reviewer` role has no tool that can send a local file, so the profile tells the
agent to ask for a link instead.

## Tools

| Tool | What it does | Costs money |
| --- | --- | --- |
| `list_models` | List the models that this key may use | No |
| `get_credits` | Show the balance of the account, not what is left on the key | No |
| `generate_image` | Make an image, or change one from a link | Yes |
| `generate_video` | Start a clip from text, an image or reference material | Yes |
| `get_video` | Look up a clip and return its link when it is done | No |

Prices are listed for each model at [flatkey.ai/models](https://flatkey.ai/models).
The options of each tool are in the
[Flatkey MCP guide](https://docs.flatkey.ai/guides/flatkey-mcp).

## What happens at the limit

- **A clip costs more than the key has left.** The server reserves the price of a
  clip before the clip starts. If the key has too little left, the call fails and
  no clip is made. The message says how much is left and how much is needed.
- **The key is used up.** Every further image or clip is refused.
- **A model is not on the key's list.** The call fails, and the message names the
  model.

The profile tells the agent to report the message and stop. To let the worker go
on, raise **Quota (USD)** in the console. The key stays the same.

The limit covers everything that the key does. It is not a limit for one job, so
name one in the brief if a single job must stay below an amount.

## If the key is missing or wrong

CAO only replaces a `${VAR}` that has a value, so an unset `FLATKEY_API_KEY`
leaves the placeholder text in place rather than failing at load time, and the
server receives that text as the key. The server still connects and lists its
tools in that case, and only the tool calls fail with
`Missing or invalid Flatkey API key`. If the agent reports that message, check
`cao env list` first (it prints values, so do not paste its output).

## Clean up

```bash
# Remove the stored key from CAO's managed env file
cao env unset FLATKEY_API_KEY

# Remove the installed profile from the local agent store
cao profile remove flatkey_producer
```

`cao install` also writes a context copy of the profile and prints its path
(`Context file: ~/.aws/cli-agent-orchestrator/agent-context/flatkey_producer.md`,
or under `$CAO_HOME_DIR` if you set it). `cao profile remove` does not delete
it, so remove that file by hand. It holds the profile text, not the key. Then
delete the key at [console.flatkey.ai/keys](https://console.flatkey.ai/keys).

## Data flow

Prompts and source links go to Flatkey (`console.flatkey.ai`), a third-party
service, and to the model services that it uses. Do not put secrets or private
repository content in a prompt. Only use pictures and video of people who agreed
to it.

The links to the results are temporary, so download what you want to keep. Anyone
who has the link of a clip can open it until it expires.

## Notes

- The profile uses `role: reviewer`, whose native tool defaults are read-only.
  Adding the `flatkey` MCP server re-introduces network egress that the role's
  defaults exclude. The profile's own constraints are prompt-level guidance
  rather than an enforced boundary.
- Every key of the account spends from the same balance. The balance that the
  agent reports therefore also changes when another key is in use.
