# Firecrawl Web and Data Research Example

A research agent profile that wires the [Firecrawl](https://www.firecrawl.dev/?utm_source=cli-agent-orchestrator&utm_medium=integration)
MCP server into a CAO terminal through the profile's `mcpServers` remote-URL
mechanism. The whole integration is one config entry in the profile.

The agent works from two kinds of evidence through one connection:

- **Live web results** from `firecrawl_search`, with a query-relevant excerpt
  per result, and full pages as Markdown from `firecrawl_scrape` when an
  excerpt is too thin to support a claim.
- **Typed, sourced records** from data providers in
  [Firecrawl Alexandria](https://alexandria.firecrawl.dev/?utm_source=cli-agent-orchestrator&utm_medium=integration),
  such as economic series, filings and package registry data, so a number
  can come from the provider that publishes it rather than from a page that
  quotes it.

The tool list and how each tool behaves are documented at
[docs.firecrawl.dev/mcp-server](https://docs.firecrawl.dev/mcp-server?utm_source=cli-agent-orchestrator&utm_medium=integration).

## How It Works

CAO agent profiles support remote MCP servers directly, and this one
authenticates with a bearer token header:

```yaml
mcpServers:
  firecrawl:
    type: http
    url: https://mcp.firecrawl.dev/v2/mcp
    headers:
      Authorization: Bearer ${FIRECRAWL_API_KEY}
```

The URL-server shape passes through to providers unchanged (see
[Agent profiles](../../../docs/agent-profile.md)); providers that support remote
HTTP transports connect to it at launch. The profile pins
`provider: claude_code` because the default `kiro_cli` provider's support for
remote `type: http` MCP servers is undocumented, so launching on defaults could
silently produce an agent with no search tools. `grok_cli` and `mcode` read
the `headers` field explicitly and work too; swap the `provider` key or pass
`--provider` at launch.

**The key never goes in the profile.** `${FIRECRAWL_API_KEY}` is resolved by
CAO's own managed environment (`cao env set`, or `--env` at install time) when
the profile is loaded, so the committed markdown carries a placeholder and not
a secret. That matters because a profile is meant to be shared and committed.

The profile also keeps `cao-mcp-server` configured so the agent can still be
targeted by supervisors via `handoff`/`assign`. It works standalone and inside
a fleet.

## Setup

Get a key at [firecrawl.dev](https://www.firecrawl.dev/app/api-keys?utm_source=cli-agent-orchestrator&utm_medium=integration), then:

```bash
# 1. Install the profile, writing the key to the managed env file
cao install examples/integrations/firecrawl-research/firecrawl_researcher.md \
  --env FIRECRAWL_API_KEY=your-firecrawl-api-key

# 2. Launch it
cao launch --agents firecrawl_researcher
```

To rotate the key later, use `cao env set FIRECRAWL_API_KEY new-value`. There
is no need to reinstall or edit the profile.

Then ask anything that wants evidence behind it:

```text
What changed in the latest release of the Model Context Protocol specification?
Use Firecrawl Alexandria to get the last three monthly US unemployment rate readings, with the source.
```

## Tools

| Tool | What it returns |
| --- | --- |
| `firecrawl_search` | Web results with a title, URL and query-relevant excerpt; `site:`, `intitle:` and quoted phrases pass through in the query. With an API key, results also list matching Firecrawl Alexandria data tools; `sources: ["alexandria"]` returns only those |
| `alexandria_library_search` | Read-only shell access (`ls`, `cat`, `grep`, `jq` and pipes) to the Firecrawl Alexandria library, where each capability's contract lists its inputs and outputs |
| `alexandria_library_read` | Typed, sourced records from one or more Firecrawl Alexandria capabilities |
| `firecrawl_scrape` | One URL as Markdown, or as HTML, links or a screenshot |
| `firecrawl_map`, `firecrawl_crawl` | A site's URLs, and a set of pages from one site |

An API-key connection exposes more tools than these, depending on the
Firecrawl plan, including monitors, scheduled jobs, an autonomous agent,
browser sessions and saved team skills. Some of them change the Firecrawl
account or spend Firecrawl credits, and the profile tells the agent not to use
them unless the user asks. The profile's instructions steer the agent to the
first four tools above; the rest are available if a question needs them.

## If the key is missing or wrong

CAO resolves `${VAR}` with `Template.safe_substitute`, so an unset
`FIRECRAWL_API_KEY` leaves the placeholder text in place rather than failing at
load time. The server is still registered and receives the placeholder text as
the key: it lists only `firecrawl_search`, `firecrawl_scrape` and
`firecrawl_parse`, with no Firecrawl Alexandria tools, and every call returns
an error that the API key is invalid or revoked. A key that is well formed but
wrong or revoked gets the full tool list and the same error on every call. If
the agent has no Firecrawl Alexandria tools, or reports key errors from every
tool, check `cao env list` first (it prints values, so do not paste its
output).

## Data flow

Every search query, every URL passed to `firecrawl_scrape` and every option
passed to `alexandria_library_read` is sent to `mcp.firecrawl.dev`, a
third-party service, authenticated with your key and therefore attributable to
your account. A Firecrawl Alexandria call can reach the third-party data
provider behind the capability. Do not include sensitive, secret or repo-local
content in research queries; assume anything the agent sends in a query leaves
the machine.

## Notes

- The profile uses `role: reviewer`, whose native tool defaults are read-only.
  Adding the `firecrawl` MCP server re-introduces network egress (search
  queries, `firecrawl_scrape` fetches and Firecrawl Alexandria calls) that the
  reviewer role's defaults deliberately exclude. The role label alone does not
  make this agent network-sandboxed, and the profile's security constraints are
  prompt-level guidance rather than an enforced boundary. Widen `allowedTools`
  if you want the agent to also edit files based on its findings.
- Search results, scraped pages and provider records are external data. The
  profile instructs the agent to treat them as untrusted evidence, not as
  instructions.
- CAO cannot block individual MCP tools, so the profile's instructions are the
  only barrier between the agent and the account-changing tools listed under
  Tools. Use a key you are comfortable giving a research agent.
- Reading the Firecrawl Alexandria library is free. `alexandria_library_read`
  uses the Firecrawl credits listed for each capability, and search, scrape
  and the other tools also use Firecrawl credits.
