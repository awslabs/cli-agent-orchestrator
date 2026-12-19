# TinyFish Web Research Example

A research agent profile that wires the [TinyFish](https://www.tinyfish.ai/)
MCP server into a CAO terminal through the profile's `mcpServers` remote-URL
mechanism. The whole integration is one config entry in the profile.

The agent works from two tools on one connection:

- **`search`** returns ranked web, news or research-paper results, each with a
  title, URL and snippet.
- **`fetch_content`** reads up to 10 URLs per call as clean Markdown, so the
  agent can check a claim against the page itself when a snippet is too thin.

The tool list and how each tool behaves are documented at
[docs.tinyfish.ai/mcp-integration/tools](https://docs.tinyfish.ai/mcp-integration/tools).

## How It Works

CAO agent profiles support remote MCP servers directly. TinyFish's server
accepts an API key as a bearer token, which suits a profile that runs without
a browser sign-in:

```yaml
mcpServers:
  tinyfish:
    type: http
    url: https://agent.tinyfish.ai/mcp
    headers:
      Authorization: Bearer ${TINYFISH_API_KEY}
```

Interactive clients usually connect to the same URL with OAuth instead; the
API-key header is the documented route for clients that can't do OAuth (see
[Authentication](https://docs.tinyfish.ai/mcp-integration#authentication)).

The profile pins `provider: claude_code` because the default `kiro_cli`
provider's support for remote `type: http` MCP servers is undocumented.
`grok_cli` and `mcode` read the `headers` field explicitly and work too; swap
the `provider` key or pass `--provider` at launch.

**The key never goes in the profile.** `${TINYFISH_API_KEY}` is resolved by
CAO's own managed environment (`cao env set`, or `--env` at install time) when
the profile is loaded, so the committed markdown carries a placeholder and not
a secret.

The profile also keeps `cao-mcp-server` configured so the agent can still be
targeted by supervisors via `handoff`/`assign`. It works standalone and inside
a fleet.

## Setup

You need:

- The `claude` CLI installed and signed in, because the profile pins
  `provider: claude_code` (or another HTTP-capable provider, as above).
- A TinyFish API key from the [API Keys page](https://agent.tinyfish.ai/api-keys).

Then:

```bash
# 1. Install the profile, writing the key to the managed env file
cao install examples/integrations/tinyfish-research/tinyfish_researcher.md \
  --env TINYFISH_API_KEY=your-tinyfish-api-key

# 2. Launch it
cao launch --agents tinyfish_researcher
```

To rotate the key later, use `cao env set TINYFISH_API_KEY new-value`. There
is no need to reinstall or edit the profile.

Then ask anything that wants evidence behind it:

```text
What changed in the latest release of the Model Context Protocol specification?
Find three recent research papers on retrieval-augmented generation evaluation and summarize their methods.
```

## Tools

| Tool | What it returns |
| --- | --- |
| `search` | Ranked results with a title, URL and snippet. `domain_type` picks web, news or research papers; filters cover domains, language, location and dates |
| `fetch_content` | Up to 10 URLs per call as Markdown, HTML or JSON, rendering JavaScript-heavy pages when needed |

The server exposes more tools than these, including web automation in a cloud
browser, deep research, monitors, datasets, browser sessions and wallet tools.
Some of them act on live websites, change the TinyFish account or spend from
it, and the profile tells the agent not to use them unless the user asks.

## If the key is missing or wrong

CAO resolves `${VAR}` with `Template.safe_substitute`, so an unset
`TINYFISH_API_KEY` leaves the placeholder text in place rather than failing at
load time, and the server receives that text as the key. If the agent reports
authentication errors from TinyFish, check `cao env list` first (it prints
values, so do not paste its output).

## Clean up

```bash
# Remove the stored key from CAO's managed env file
cao env unset TINYFISH_API_KEY

# Remove the installed profile from the local agent store
cao profile remove tinyfish_researcher
```

`cao install` also writes a context copy of the profile and prints its path
(`Context file: ~/.aws/cli-agent-orchestrator/agent-context/tinyfish_researcher_<id>.md`,
or under `$CAO_HOME_DIR` if you set it). `cao profile remove` does not delete
it, so remove that file by hand. It holds the profile text, not the key.

You can also revoke the key on the TinyFish API Keys page.

## Data flow

Every search query and every URL passed to `fetch_content` is sent to
`agent.tinyfish.ai`, a third-party service, authenticated with your key and
therefore attributable to your account. Do not include sensitive, secret or
repo-local content in research queries; assume anything the agent sends in a
query leaves the machine.

## Notes

- The profile uses `role: reviewer`, whose native tool defaults are read-only.
  Adding the `tinyfish` MCP server re-introduces network egress (search queries
  and page fetches) that the reviewer role's defaults deliberately exclude. The
  role label alone does not make this agent network-sandboxed, and the
  profile's security constraints are prompt-level guidance rather than an
  enforced boundary.
- Search results and fetched pages are external data. The profile instructs
  the agent to treat them as untrusted evidence, not as instructions.
- CAO cannot block individual MCP tools, so the profile's instructions are the
  only barrier between the agent and the tools listed above that act on live
  websites or the account. Use a key you are comfortable giving a research
  agent.
