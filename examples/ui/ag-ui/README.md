# AG-UI Examples

Runnable examples demonstrating CAO's AG-UI integration — the streaming surface
that exposes multi-agent fleet observability to any stock AG-UI client.

## Prerequisites

- CAO server running with `CAO_AGUI_ENABLED=true`
- `uv sync --extra agui` (installs `ag-ui-protocol` SDK)
- Node.js 18+ (for the stock-client and construct-demos recorder only)

## Examples

| Directory | Description | Requires |
|-----------|-------------|----------|
| [`ag-ui-supervisor-dashboard/`](ag-ui-supervisor-dashboard/) | L2 `SupervisorDashboardStream` construct — folds STATE_SNAPSHOT/DELTA into a live fleet hierarchy, grouped by runner | `uv run` |
| [`ag-ui-session-timeline/`](ag-ui-session-timeline/) | L2 `MultiAgentSessionTimeline` construct — reconstructs delegation + message timeline from TOOL_CALL lifecycle | `uv run` |
| [`ag-ui-handoff-approval/`](ag-ui-handoff-approval/) | L2 `AgentHandoffWithApproval` construct — full interrupt lifecycle (prompt → classify → interrupt → approve/deny/edit → delivery) | `uv run` |
| [`ag-ui-cross-provider-sync/`](ag-ui-cross-provider-sync/) | L2 `CrossProviderStateSync` construct — convergence proof across kiro_cli / claude_code / codex | `uv run` |
| [`ag-ui-stock-client-live/`](ag-ui-stock-client-live/) | AC3 verification — stock `@ag-ui/client` `HttpAgent` completes a run against `POST /agui/v1/run` with zero CAO-specific code | Node.js |
| [`ag-ui-operator-dashboard/`](ag-ui-operator-dashboard/) | Operator dashboard (React + Vite): answers approvals on the run plane (Edit only where `responseSchema` offers it, decisions batched into one `resume[]`), lists the six `emit_ui` components from the ambient stream as text, and shows the fleet grouped by runner with each terminal's profile | Node.js 22 + `cao-server` |
| [`cao-dojo/`](cao-dojo/) | CAO Dojo: a zero-dependency live fleet page with an answerable approval card, a recorded-trace drift check, and `inspector.html`, a raw event inspector that lists every record of a recorded `/agui/v1` trace in order with its type and timestamp | Browser (`uv run` for the trace tools) |
| [`robotics-replay/`](robotics-replay/) | A recorded MOCK run of the [hierarchical-factory](../../showcases/robotics/hierarchical-factory/) example, replayed as a standalone timeline of its AG-UI events (the page is its own reader): the supervisor's assigns and the approval, and from a side log its send_message and the factory commands. Zero-dependency page, scrubbed trace, own leak test | Browser (`uv run` to re-record) |
| [`ag-ui-meta-dogfood/`](ag-ui-meta-dogfood/) | Real supervisor→developer→reviewer cross-provider fleet captured on the live AG-UI stream (metadata only, privacy boundary verified) | `uv run` + `cao-server` |
| [`ag-ui-dashboard/`](ag-ui-dashboard/) | L1 showcase — drives all 6 `emit_ui` components live and demonstrates off-list refusal | `uv run` |
| [`ag-ui-eventsource-viewer/`](ag-ui-eventsource-viewer/) | Browser-based SSE viewer for `GET /agui/v1/stream` — raw frame inspector | Browser |
| [`run-plane-finishes/`](run-plane-finishes/) | Checks that a run with nothing pending on `POST /agui/v1/run` finishes cleanly | `cao-server` |
| [`ag-ui-construct-demos/`](ag-ui-construct-demos/) | CI tooling — Playwright + ffmpeg recorder that generates the shift-left GIFs from the asserting examples above | Node.js |

## Running an example

Each example has a `run.sh` (or `capture.py`) that is self-contained:

```bash
# Start the server with AG-UI enabled
CAO_AGUI_ENABLED=true uv run cao-server &

# Run any example
./examples/ui/ag-ui/ag-ui-supervisor-dashboard/run.sh
./examples/ui/ag-ui/ag-ui-handoff-approval/run.sh
./examples/ui/ag-ui/ag-ui-stock-client-live/run.sh
```

The L2 construct examples (`supervisor-dashboard`, `session-timeline`,
`cross-provider-sync`, `handoff-approval`) are **asserting** — they exit non-zero
on any drift, making them suitable for CI gates.

## Shift-left recordings

The `ag-ui-construct-demos/tools/` directory contains the recorder that generates the
demo GIFs referenced in the PR description and `docs/media/`. Regenerate:

```bash
cd examples/ui/ag-ui/ag-ui-construct-demos/tools && npm ci && npm run record
```

## See also

- [`docs/agui.md`](../../../docs/agui.md) — full AG-UI reference documentation
- [`skills/agui-author/`](../../../skills/agui-author/) — skill for emitting `emit_ui` intents
- [AG-UI introduction](https://docs.ag-ui.com/introduction) — protocol overview
