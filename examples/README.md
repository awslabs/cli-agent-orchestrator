# Examples

Runnable examples for CAO, in five groups. They go from small to large:
start with **basics**, end with **showcases**.

| Group | What is in it |
|-------|---------------|
| [`basics/`](basics/README.md) | One CAO idea per example: delegation, providers, tool limits, skills, workflows, schedules |
| [`integrations/`](integrations/README.md) | CAO with an outside service, an MCP server or a plugin |
| [`ui/`](ui/README.md) | Ways to watch and steer a running fleet |
| [`deploy/`](deploy/README.md) | Run CAO on EC2, Kubernetes or across many machines |
| [`showcases/`](showcases/README.md) | Large end-to-end demos that combine many features |

## New to CAO?

1. [`basics/assign/`](basics/assign/README.md): a supervisor hands work to
   workers, in parallel and in order.
2. [`basics/cross-provider/`](basics/cross-provider/README.md): the same team,
   with workers on different providers.
3. [`basics/tool-restrictions/`](basics/tool-restrictions/README.md): what each
   role is allowed to run.
4. [`basics/workflow/`](basics/workflow/README.md): turn a multi-step job into
   a repeatable workflow.

## Every example

### [Basics](basics/README.md)

- [`codex-basic/`](basics/codex-basic/README.md): agents on the Codex CLI
- [`assign/`](basics/assign/README.md): `assign` and `handoff` together
- [`worktree/`](basics/worktree/README.md): parallel workers, each in its own Git worktree
- [`cross-provider/`](basics/cross-provider/README.md): a supervisor and workers on different providers
- [`model-mix/`](basics/model-mix/README.md): the same roles on different models
- [`tool-restrictions/`](basics/tool-restrictions/README.md): tool access per role
- [`skills/`](basics/skills/README.md): the skill lifecycle
- [`comprehension-gate/`](basics/comprehension-gate/README.md): a coach helps you understand a slice after its first review
- [`headless-ci/`](basics/headless-ci/README.md): one agent in CI
- [`workflow/`](basics/workflow/README.md): a Python `cao workflow`
- [`scheduled-flow/`](basics/scheduled-flow/README.md): a prompt on a cron schedule

### [Integrations](integrations/README.md)

- [`aws/`](integrations/aws/README.md): AWS cloud-ops agents
- [`ops-mcp/`](integrations/ops-mcp/README.md): drive CAO over the ops MCP server
- [`cooper-email-inbox/`](integrations/cooper-email-inbox/README.md): an agent with its own inbox
- [`cohesivity-backend/`](integrations/cohesivity-backend/README.md): a worker that provisions a backend
- [`deed-page-publisher/`](integrations/deed-page-publisher/README.md): publish a web page
- [`fxmacrodata-macro/`](integrations/fxmacrodata-macro/README.md): macro-economic release analysis
- [`serply-research/`](integrations/serply-research/README.md): research with Scholar and News
- [`firecrawl-research/`](integrations/firecrawl-research/README.md): research with the web and Firecrawl Alexandria
- [`tinyfish-research/`](integrations/tinyfish-research/README.md): research with web, news and research-paper search
- [`searchapi-research/`](integrations/searchapi-research/README.md): research with Google web, News and Scholar search
- [`health-vietnam/`](integrations/health-vietnam/README.md): zero-auth medical reference and clinical calculators over remote MCP
- [`magic-hour-media/`](integrations/magic-hour-media/README.md): images, short clips and voiceovers from a brief
- [`flatkey-media/`](integrations/flatkey-media/README.md): images and short clips with a key that has its own spending limit
- [`martllm-media/`](integrations/martllm-media/README.md): pictures, video, music and voiceovers under a dollar cap per request
- [`loadcap-build-queue/`](integrations/loadcap-build-queue/README.md): parallel workers whose builds and test suites take turns
- [`obsidian-vault-demo/`](integrations/obsidian-vault-demo/README.md): an Obsidian vault as memory
- [`plugins/`](integrations/plugins/README.md): event plugins (Discord, account quotas)
- [`agent-plugins/`](integrations/agent-plugins/README.md): agent plugin install, bench and dog-food

### [UI](ui/README.md)

- [`ag-ui/`](ui/ag-ui/README.md): the AG-UI stream and its clients
- [`mcp-apps/`](ui/mcp-apps/README.md): the MCP Apps fleet UI
- [`herdr-app-cao-window/`](ui/herdr-app-cao-window/README.md): a CAO window for the Herdr app
- [`apps/`](ui/apps/README.md): trying and testing the CAO Shelf for [Kiro Crew](ui/apps/cao-shelf/kiro-crew/README.md) and [Hermes](ui/apps/cao-shelf/hermes/README.md); the apps themselves are in [the repository-root `apps/` folder](../apps/README.md)

### [Deploy](deploy/README.md)

- [`ec2/`](deploy/ec2/README.md): CAO on one always-on EC2 box
- [`eks/`](deploy/eks/README.md): elastic workers on Kubernetes
- [`fleet/`](deploy/fleet/README.md): one coordinator, many CAO nodes
- [`decision-model-host/`](deploy/decision-model-host/README.md): a self-hosted decision model

### [Showcases](showcases/README.md)

- [`aidlc-portfolio/`](showcases/aidlc-portfolio/README.md): AI-DLC workflows as one portfolio
- [`robotics/`](showcases/robotics/README.md): agent teams running simulated robots
- [`pr-health/`](showcases/pr-health/README.md): a pull request health workflow
- [`super-agent/`](showcases/super-agent/README.md): one conductor and a PR shepherd
- [`evolution-agent/`](showcases/evolution-agent/README.md): an evolution agent as a CAO workflow, with its safety core

## Adding an example

Put it in the group that fits, as `examples/<group>/<name>/`. Give it a
`README.md` with these parts: what it shows, what it needs, how to run it, and
how to clean up. Add a row to the group's `README.md` and a line above.
`test/examples/test_examples_index.py` fails if either is missing.
