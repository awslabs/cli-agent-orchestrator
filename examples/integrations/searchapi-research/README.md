# SearchApi Web Research Example

A research agent profile that wires the [SearchApi](https://www.searchapi.io/)
MCP server into a CAO terminal through the profile's `mcpServers` remote-URL
mechanism. The whole integration is one config entry in the profile.

The agent works from four tools on one connection:

- **`google_search_light`**, **`google_news_light`** and **`google_scholar`**
  return Google web, Google News and Google Scholar results as Markdown
  tables, each row with a title, link and snippet, plus dates, sources or
  citation data where the engine has them.
- **`google_resolve`** turns the Google redirect links that many web and news
  results carry (`https://www.google.com/goto?url=...`) into the publisher
  URLs, so the agent cites the page and not the redirect.

The server and its tools are documented at
[searchapi.io/integrations/mcp](https://www.searchapi.io/integrations/mcp).

## How It Works

CAO agent profiles support remote MCP servers directly. SearchApi's server
accepts an MCP token in a header, which suits a profile that runs without a
browser sign-in:

```yaml
mcpServers:
  searchapi:
    type: http
    url: https://www.searchapi.io/mcp
    headers:
      X-MCP-Token: ${SEARCHAPI_MCP_TOKEN}
```

The token is not the SearchApi REST API key: the server answers the API key
with a 401. You create an MCP integration in the SearchApi dashboard and copy
its token. Interactive clients usually connect to the same URL with OAuth
instead; the header is the route for clients that can't do OAuth.

The profile pins `provider: claude_code` because the default `kiro_cli`
provider's support for remote `type: http` MCP servers is undocumented.
`grok_cli` and `mcode` read the `headers` field explicitly and work too; swap
the `provider` key or pass `--provider` at launch.

**The token never goes in the profile.** `${SEARCHAPI_MCP_TOKEN}` is resolved
by CAO's own managed environment (`cao env set`, or `--env` at install time)
when the profile is loaded, so the committed markdown carries a placeholder
and not a secret.

The profile also keeps `cao-mcp-server` configured so the agent can still be
targeted by supervisors via `handoff`/`assign`. It works standalone and inside
a fleet.

## Setup

You need:

- The `claude` CLI installed and signed in, because the profile pins
  `provider: claude_code` (or another HTTP-capable provider, as above).
- A SearchApi MCP token: create an integration at
  [searchapi.io/mcp_integrations](https://www.searchapi.io/mcp_integrations)
  and copy its token.

Then:

```bash
# 1. Install the profile, writing the token to the managed env file
cao install examples/integrations/searchapi-research/searchapi_researcher.md \
  --env SEARCHAPI_MCP_TOKEN=your-searchapi-mcp-token

# 2. Launch it
cao launch --agents searchapi_researcher
```

To rotate the token later, use `cao env set SEARCHAPI_MCP_TOKEN new-value`.
There is no need to reinstall or edit the profile.

Then ask anything that wants evidence behind it:

```text
What changed in the latest release of the Model Context Protocol specification?
Find three recent research papers on retrieval-augmented generation evaluation and summarize their methods.
```

## Tools

| Tool | What it returns |
| --- | --- |
| `google_search_light` | Google web results with a title, link, snippet and sometimes a date. Filters cover country (`gl`), location and SafeSearch |
| `google_news_light` | Google News articles with a source and date. `time_period` narrows to the last hour, day, week, month or year |
| `google_scholar` | Papers with authors, publication, snippet and citation data. `as_ylo` / `as_yhi` narrow by year, `cites` lists citing papers |
| `google_resolve` | Destination URLs for up to 25 `link_token` values taken from the other tools' results |

The server exposes many more tools, for other Google products (Maps,
Shopping, Flights, Hotels, Jobs, Trends and more) and other engines (Bing,
YouTube, Amazon and more). They are all read-only searches, but each call
counts against the SearchApi account, so the profile tells the agent to stay
with the four above unless the question needs another source.

## Redirect links

Many Google web and news results link to a Google redirect
(`https://www.google.com/goto?url=...` or `https://www.google.com/url?...`)
rather than to the publisher page, and such a link does not always open the
publisher page. Those rows carry a `link_token`. The profile tells the agent
to resolve the tokens of the results it cites with `google_resolve` before
citing them, and to say so when a link could not be resolved.

## If the token is missing or wrong

CAO resolves `${VAR}` with `Template.safe_substitute`, so an unset
`SEARCHAPI_MCP_TOKEN` leaves the placeholder text in place rather than
failing at load time, and the server receives that text as the token and
rejects it with a 401 (`invalid_token`). The same happens if you pass the
REST API key instead of an MCP token. If the agent reports authentication
errors from SearchApi, check `cao env list` first (it prints values, so do
not paste its output).

## Clean up

```bash
# Remove the stored token from CAO's managed env file
cao env unset SEARCHAPI_MCP_TOKEN

# Remove the installed profile from the local agent store
cao profile remove searchapi_researcher
```

`cao install` also writes a context copy of the profile and prints its path
(`Context file: ~/.aws/cli-agent-orchestrator/agent-context/searchapi_researcher.md`,
or under `$CAO_HOME_DIR` if you set it). `cao profile remove` does not delete
it, so remove that file by hand. It holds the profile text, not the token.

You can also delete the integration on the SearchApi MCP integrations
page.

## Data flow

Every search query and every `link_token` passed to `google_resolve` is sent
to `www.searchapi.io`, a third-party service, authenticated with your token
and therefore attributable to your account. Do not include sensitive, secret
or repo-local content in research queries; assume anything the agent sends in
a query leaves the machine.

## Notes

- The profile uses `role: reviewer`, whose native tool defaults are read-only.
  Adding the `searchapi` MCP server re-introduces network egress (search
  queries) that the reviewer role's defaults deliberately exclude. The role
  label alone does not make this agent network-sandboxed, and the profile's
  security constraints are prompt-level guidance rather than an enforced
  boundary.
- Search results are external data. The profile instructs the agent to treat
  them as untrusted evidence, not as instructions.
- The agent sees titles and snippets, not full pages. The profile tells it
  not to claim more than a snippet shows.
- CAO cannot block individual MCP tools, so the profile's instructions are the
  only thing that keeps the agent on the four tools above.
