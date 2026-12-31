# `cao_mcp_apps` — MCP Apps UI surface

The browser-free, JIT-free **frontend** for CAO's
[MCP Apps](https://modelcontextprotocol.io/extensions/apps/overview) (SEP-1865)
fleet UI. Each view is built into a **single, self-contained HTML file** (all JS
and CSS inlined — no external assets) and shipped inside the Python wheel at
`src/cli_agent_orchestrator/ext_apps/apps_static/`, where the built-in `mcp_apps`
plugin serves it to an MCP App–capable host (Claude / Claude Desktop, ChatGPT,
VS Code GitHub Copilot, Microsoft 365 Copilot, Goose, Postman, MCPJam,
Archestra.AI — see the
[client matrix](https://modelcontextprotocol.io/extensions/client-matrix)).

This package is **build-time only** — Node is not required to *run* CAO. You only
need it to develop, test, or rebuild these views. For the feature overview and
host setup, see [`../docs/mcp-apps.md`](../docs/mcp-apps.md).

## Views

| Resource URI            | Source entry                       | Built artifact         |
| ----------------------- | ---------------------------------- | ---------------------- |
| `ui://cao/dashboard`    | `src/dashboard/dashboard.html`     | `apps_static/dashboard.html` |
| `ui://cao/agent`        | `src/agent/agent.html`             | `apps_static/agent.html` |
| `ui://cao/event-stream` | `src/event-stream/event-stream.html` | `apps_static/event-stream.html` |
| `ui://cao/graph`        | `src/graph/graph.html`              | `apps_static/graph.html` |

Shared building blocks live in `src/shared/` (the `McpApp` postMessage/JSON-RPC
bridge, status/event/task components, and the RFC-6902 patch helpers).

## Layout

```
cao_mcp_apps/
├── src/
│   ├── dashboard/      # ui://cao/dashboard view + entry
│   ├── agent/          # ui://cao/agent view + entry
│   ├── event-stream/   # ui://cao/event-stream view + entry
│   ├── graph/          # ui://cao/graph view + entry
│   ├── shared/         # McpApp bridge, components, patch helpers, types
│   └── test/           # unit/component/integration tests + Mock Host harness
├── e2e/                # Playwright specs + standalone harness server
├── scripts/            # JIT scan, bundle-size budget, coverage ratchet, demo
├── vite.config.ts      # shared single-file build factory (+ per-view configs)
├── vitest.config.ts    # unit/component/integration test + coverage config
└── playwright.config.ts
```

## Prerequisites

- Node.js 20+ and npm.

```bash
cd cao_mcp_apps
npm install
```

Use npm 10+ with install scripts enabled. The private local `braces-compat`
adapter re-exports the canonical dependency
`@dieub/braces-depth-guard@3.0.3-pn.3`. Keep `.npmrc`'s `install-links=false`
setting and include `braces-compat/` and `../vendor/` when installing the project.
The unchanged fork tarball is [vendored in the repository](../vendor/README.md),
so a cold install does not depend on its registry availability. `postinstall`
applies the shared
[`../patches/@dieub+braces-depth-guard+3.0.3-pn.3.patch`](../patches/@dieub+braces-depth-guard+3.0.3-pn.3.patch)
and fails if it cannot apply. The patch adds a bound on acyclic AST ancestor
traversal to the fork's parser, recursive-AST, and cycle guards.
`npm run test:dependencies` verifies the installed mitigation and its consumers;
`npm run build:all` runs it automatically.

The lockfile retains the fork's real package identity, version, and integrity.
This is a third-party replacement, not an official fixed release or an advisory
exemption. The repository's
[Dependency Security gate](../SECURITY.md#full-dependency-gate) includes
development dependencies and blocks every HIGH/CRITICAL finding.

`source-map-js` is locked to the upstream security release 1.2.2 for
CVE-2026-93749, consistently with the docs and web toolchains. See
[upstream security releases](../SECURITY.md#additional-upstream-security-releases);
a single-project dependency update does not clear findings in other graphs.

## Commands

| Command | Description |
| --- | --- |
| `npm run typecheck` | `tsc --noEmit` type check. |
| `npm test` | Run the Vitest unit/component/integration suites once. |
| `npm run test:watch` | Vitest in watch mode. |
| `npm run test:e2e` | Playwright E2E (builds bundles + starts the harness server first). |
| `npm run build:all` | Build all four single-file views into `apps_static/`. |
| `npm run build:dashboard` / `build:agent` / `build:events` / `build:graph` | Build one view. |
| `npm run scan:jit` | Fail if any built bundle contains a JIT token (`eval`/`new Function`). |
| `npm run check:size` | Enforce the per-bundle gzipped size budget. |
| `npm run coverage:ratchet` | Fail if measured coverage drops below the recorded floors. |
| `npm run demo` | Record the dashboard → agent → event-stream walk-through. |

## Design guarantees

- **Single-file output.** `vite-plugin-singlefile` inlines all JS/CSS so each view
  is one HTML document the host can load with no asset server.
- **JIT-free / no `unsafe-eval`.** Builds target `es2021` and ship no
  `eval`/`new Function`; `npm run scan:jit` fails the build if a JIT token slips
  in, which lets the bundle run under the spec's no-`unsafe-eval` CSP.
- **HTTP-only MCP boundary.** The Python guard `test/test_http_only_boundary.py`
  keeps the views talking to the backend over the audited HTTP surface only.

## CI

Four jobs in [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) cover this
package:

- **CAO MCP Apps** — install → typecheck → unit tests with coverage → `build:all`
  → JIT scan → bundle-size budget → HTTP-only guard.
- **Coverage ratchet** — reads the combined coverage of the Unit Tests (3.12)
  parts and the frontend coverage summary.
- **CAO MCP Apps E2E (Playwright)** — installs Chromium and runs the E2E specs.
- **Dependency Security** — audits all locked graphs, including development
  dependencies and unfixed advisories, and independently verifies the installed
  dependency mitigations.

### Coverage ratchet

`scripts/coverage-ratchet.mjs` reads the coverage floors from the repo-root
[`.coverage-baseline.json`](../.coverage-baseline.json) and fails CI if the
Python line coverage or the frontend line coverage drops below its floor (a
`null` floor is record-only). Python branch coverage is also collected and
reported as its own `python_branch` metric, seeded with a `null` floor until a
full-suite run establishes a baseline, so it is record-only today. Frontend
coverage comes from Vitest's `coverage-summary.json` (`provider: "v8"`),
scoped to the `coverage.include` globs in `vitest.config.ts`.

> **Note on the V8 coverage number.** Vitest 4 / `@vitest/coverage-v8` 4 compute
> V8 line coverage via AST-based remapping (replacing the older, less accurate
> `v8-to-istanbul` mapping). The reported percentage for the same tests is
> therefore lower — and more accurate — than under Vitest 2/3. If you bump these
> tooling majors, re-measure with `npx vitest run --coverage` and either add
> tests to stay above the floor or re-baseline `.coverage-baseline.json` with a
> documented rationale, rather than assuming a regression in the code itself.
