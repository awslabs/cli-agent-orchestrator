# Integrations

CAO working with an outside service, an MCP server or a plugin.

| Example | Shows | Needs |
|---------|-------|-------|
| [`aws/`](aws/README.md) | Cloud-ops agents for CloudWatch Logs, DynamoDB, SQS and Step Functions | AWS account |
| [`ops-mcp/`](ops-mcp/README.md) | A full CAO session driven from outside, over the ops MCP server | `cao-server` |
| [`cooper-email-inbox/`](cooper-email-inbox/README.md) | An agent with its own email inbox, via Cooper Email | Cooper Email API key |
| [`cohesivity-backend/`](cohesivity-backend/README.md) | A worker that provisions a backend with Cohesivity | Nothing extra |
| [`deed-page-publisher/`](deed-page-publisher/README.md) | An agent that publishes a web page with deed.page | Nothing extra |
| [`fxmacrodata-macro/`](fxmacrodata-macro/README.md) | An analyst that reads macro-economic releases | Optional API key |
| [`serply-research/`](serply-research/README.md) | A researcher that cites Scholar and News results | Serply API key |
| [`firecrawl-research/`](firecrawl-research/README.md) | A researcher that cites web pages and Firecrawl Alexandria data | Firecrawl API key |
| [`tinyfish-research/`](tinyfish-research/README.md) | A researcher that cites web, news and research-paper results, reading full pages when needed | TinyFish API key |
| [`searchapi-research/`](searchapi-research/README.md) | A researcher that cites Google web, News and Scholar results, resolving Google redirect links | SearchApi MCP token |
| [`health-vietnam/`](health-vietnam/README.md) | A clinical reference assistant using zero-auth medical search and 41 validated calculators | Nothing extra |
| [`magic-hour-media/`](magic-hour-media/README.md) | A worker that makes images, short clips and voiceovers and reports what they cost | Magic Hour API key |
| [`flatkey-media/`](flatkey-media/README.md) | A worker that makes images and short clips with a key that has its own spending limit | Flatkey API key |
| [`martllm-media/`](martllm-media/README.md) | A worker that prices each picture, video, track or voiceover first and sends a per-request dollar cap the server enforces | MartLLM API key |
| [`loadcap-build-queue/`](loadcap-build-queue/README.md) | Parallel workers whose builds and test suites take turns on one computer | loadcap |
| [`obsidian-vault-demo/`](obsidian-vault-demo/README.md) | An Obsidian vault as a memory source, in a scratch home | Nothing extra |
| [`plugins/`](plugins/README.md) | Event plugins: forward messages to Discord, or report the account quotas of your agent CLIs | Discord webhook, or a logged-in agent CLI |
| [`agent-plugins/`](agent-plugins/README.md) | Install agent plugins, with a benchmark and a dog-food run | `claude`, `kiro-cli` |

Next: [`ui/`](../ui/README.md) shows ways to see and steer a running fleet.
