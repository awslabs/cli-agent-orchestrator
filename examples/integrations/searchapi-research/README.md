# SearchApi Web Research Example

A research agent profile that wires the [SearchApi](https://www.searchapi.io/)
MCP server into a CAO terminal, and resolves Google redirect links before it
cites them.

The profile uses the same remote-URL mechanism as
[`serply-research/`](../serply-research/README.md). Read that example first
for how `mcpServers`, the `${VAR}` placeholder and the `provider: claude_code`
pin work. This page covers what is different here: the redirect links and the
token.

## Redirect links

Many Google web and news results link to a Google redirect
(`https://www.google.com/goto?url=...` or `https://www.google.com/url?...`)
rather than to the publisher page, and such a link does not always open the
publisher page. An agent that cites it gives the reader a source they may not
be able to check.

Those rows carry a `link_token`. The profile tells the agent to collect the
tokens of the results it plans to cite, resolve them in one `google_resolve`
call, and say so when a link could not be resolved.

## Setup

You need:

- The `claude` CLI installed and signed in, because the profile pins
  `provider: claude_code`.
- A SearchApi MCP token: create an integration at
  [searchapi.io/mcp_integrations](https://www.searchapi.io/mcp_integrations)
  and copy its token. This is not the SearchApi REST API key, which the MCP
  server rejects with a 401.

Then:

```bash
# 1. Install the profile, writing the token to the managed env file
cao install examples/integrations/searchapi-research/searchapi_researcher.md \
  --env SEARCHAPI_MCP_TOKEN=your-searchapi-mcp-token

# 2. Launch it
cao launch --agents searchapi_researcher
```

Then ask anything that wants evidence behind it:

```text
What changed in the latest release of the Model Context Protocol specification?
Find three recent research papers on retrieval-augmented generation evaluation and summarize their methods.
```

If every search fails with a 401 (`invalid_token`), the token is unset or is
the REST API key. Check `cao env list` (it prints values, so do not paste its
output).

## Tools

| Tool | What it returns |
| --- | --- |
| `google_search_light` | Google web results with a title, link, snippet and sometimes a date |
| `google_news_light` | Google News articles with a source and date. `time_period` narrows to the last hour, day, week, month or year |
| `google_scholar` | Papers with authors, publication, snippet and citation data. `as_ylo` / `as_yhi` narrow by year, `cites` lists citing papers |
| `google_resolve` | Destination URLs for up to 25 `link_token` values taken from the other tools' results |

The server exposes [many more tools](https://www.searchapi.io/integrations/mcp),
all read-only searches. The profile's instructions prefer these four and allow
another one when a question needs it. That is guidance only: CAO cannot block
individual MCP tools.

## Clean up

```bash
# Remove the stored token from CAO's managed env file
cao env unset SEARCHAPI_MCP_TOKEN

# Remove the installed profile from the local agent store
cao profile remove searchapi_researcher
```

`cao profile remove` leaves the context copy that `cao install` wrote and
printed (`Context file: ...`). Remove that file by hand. It holds the profile
text, not the token.

## Data flow

Every search query and every `link_token` passed to `google_resolve` is sent
to `www.searchapi.io`, a third-party service, authenticated with your token
and therefore attributable to your account. The `reviewer` role's read-only
defaults do not prevent this, and the profile's security constraints are
prompt-level guidance, not an enforced boundary. Do not include sensitive,
secret or repo-local content in research queries.
