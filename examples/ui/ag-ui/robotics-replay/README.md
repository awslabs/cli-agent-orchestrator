# Robotics replay: a mock factory run as an AG-UI timeline

This example replays one recorded run of the [hierarchical-factory](../../../showcases/robotics/hierarchical-factory/)
example as a standalone timeline of its AG-UI events (#1166). The page is its own reader of the
recorded frames: it uses neither `MultiAgentSessionTimeline` nor the operator dashboard's
timeline. It shows what the AG-UI layer adds to the robotics viewer: CAO's own orchestration events, meaning the supervisor's agent-to-agent
`assign` calls and an operator approval. The recorder asks for that approval before it lets
the simulated robots move (the example's `allow_motion` gate). The trace itself does not say
what was approved: CAO drops the prompt body before the card reaches the stream
(`services/agui/handoff_approval.py`), and the [CAO Dojo](../cao-dojo/)'s leak rule L11 refuses an
approval card or interrupt whose `message` is not empty.

The supervisor's calls follow the factory example's
[`factory_supervisor.md`](../../../showcases/robotics/hierarchical-factory/factory_supervisor.md): one `assign`
per team manager, and, when the west line blocks, one `send_message` to west's own manager to
set its pace (no `handoff`, no fifth seat). On the stream that `send_message` is a
`CUSTOM cao.message_dispatched` frame, which the Dojo's leak rule L9 refuses (it refuses `RAW`
frames and any `CUSTOM` frame other than `cao.generative_ui`), so the recorder takes it out of
the trace and keeps it in the side log, a second file beside the trace
([`trace/factory-command-log.json`](trace/factory-command-log.json)), and refuses to write unless
it removed exactly the messages it logged. The managers' own reports to the supervisor are not
made. The trace names the four seats `terminal-1` to `terminal-4` in launch order: `terminal-1`
is the supervisor, and `terminal-2`, `terminal-3` and `terminal-4` are the managers of east,
middle and west, which the side log calls `east`, `middle` and `west`.

**This is a MOCK run.** The agents are `mock_cli` seats and the supervisor's and managers'
decisions are scripted by the recorder. The CAO server, its AG-UI streams, the approval card and
the MuJoCo factory floor (simple biped proxies) are real. Nothing here says anything about how
well a real agent would run the factory.

## What is in it

| File | What it is |
|---|---|
| [`replay.html`](replay.html), [`replay-rows.js`](replay-rows.js) | The replay page and its row builder. Zero dependencies. It reads the two files below and nothing else: no stream, no `cao-server`, no `CAO_AGUI_ENABLED`, nothing written. |
| [`replay-rows.test.mjs`](replay-rows.test.mjs) | `node --test` cases for the row builder and the page: an empty trace, a trace with no `_meta` line and a truncated last line fail with a named error, a side-log entry without a whole-number `after_tool_calls` is refused, a command without arguments still renders, and side-log entries are placed after the tool call they followed and by sim time. The committed files give exactly the 28 rows the page shows (kind, label and detail of each). The page itself is run against a fake DOM: it shows those 28 rows, fetches both files without credentials, and shows no rows when the side log has no `final_team_status`. `test/examples/test_robotics_replay_trace.py` runs them. |
| [`trace/robotics-mock-trace.ndjson`](trace/robotics-mock-trace.ndjson) | The recorded AG-UI trace (`cao-dojo-trace/1`), 47 records: 3 `assign` calls, each opened and closed, one `approval_card` raised, the resume with `approved: true`, and two resolutions of that card: first with outcome `expired`, then with outcome `approve`. The trace shows the order, not the cause. The order is consistent with how CAO's approval bridge does it (`services/agui/handoff_approval.py`): while the decision is being delivered the prompt goes away and `expire()` resolves the card as `expired`, and once delivery succeeds the decision is committed and the card is resolved again as `approve` ("delivery beats expire"). Each `assign` closes with `closedBy: "completion"`, but only because the recorder deletes the session: CAO closes the open calls at teardown, just before the five `endReason: killed` rows. In this mock run no manager completed anything. Scrubbed by the CAO Dojo's `trace_scrub.py` and checked by its `trace_leaks.py`. |
| [`trace/factory-command-log.json`](trace/factory-command-log.json) | The side log. `commands`: the factory commands (`form_team`, `start_line`, `start_shipping`, `set_pace`) the managers would send; they are **not** AG-UI events, and the page labels them `factory`. `messages`: the supervisor's one `send_message` to west's manager, shown as a `call` row marked as coming from the side log. The page places each entry after the tool call it followed. |
| [`tools/record_robotics_trace.py`](tools/record_robotics_trace.py), [`tools/run.sh`](tools/run.sh), [`tools/mock-factory-agent.md`](tools/mock-factory-agent.md), [`tools/replay_lifecycle.py`](tools/replay_lifecycle.py), [`tools/replay_output.py`](tools/replay_output.py) | The recorder. It starts a private `cao-server` (own `CAO_HOME_DIR`, own tmux server, loopback port 19931 by default, never 9889). After it deletes the session it waits, within one 60 s bound, for every tool call and subagent run it opened to be closed on the stream, and refuses to write a trace that still has one open. `replay_output.py` holds the side-log rule and writes the trace and the side log only when both pass their checks; a refusal writes neither file. |

## Replay it

```bash
cd examples/ui/ag-ui/robotics-replay
python3 -m http.server 8791 --bind 127.0.0.1
# http://127.0.0.1:8791/replay.html
```

Use Play, Step, Show all and Reset.

## Record it again

Needs `tmux`, `uv`, `perl` (for the run's 420 s alarm) and a checkout synced with
`uv sync --extra agui`; the cleanup also uses `python3` and `ps` to verify a pid before it
signals it. The recorder installs `mujoco` and `pyyaml` for the run only, at the versions
`examples/showcases/robotics/hierarchical-factory/pyproject.toml` pins (a test checks that they agree). The committed trace was recorded with MuJoCo 4.0.1.

```bash
examples/ui/ag-ui/robotics-replay/tools/run.sh /tmp/robotics-out
```

It writes both files, and refuses to write the trace if `trace_leaks.check` reports a finding.
If the run fails, `run.sh` still removes its scratch directory, but first copies the private
server's log to `<out-dir>/cao-dojo-trace.<id>.server.log` and prints that path.
A re-record is **not byte-identical**: the `host` entry carries the machine's own load and
memory figures, timing shifts a few ids, and the number of `STATE_DELTA` frames varies with
how the fleet snapshots fall (18 in the committed trace, 19 in one re-record). The calls, the
approval and the side log are the same. The shape of the run does not change. No CI job
re-records this trace: the tests below read the committed files, not a recording. `_meta.cao_build` names the CAO commit the recorder ran
against.

The leak rule matches the recording machine's own login and host name. If yours is one of the
trace's own words (for example a profile name such as `developer` or `reviewer`), the recorder
refuses to write; the tests pin a neutral login and host name, so they do not depend on yours.

## Checks

```bash
uv run pytest test/examples/test_robotics_replay_trace.py
```

- The published trace has no leak finding, and is exactly what `trace_scrub.normalise` writes.
- **Negative control:** four copies, each with one leak injected (a raw id inside a `STATE_DELTA`
  value, a raw `metadata.cao.sender`, a raw `runId`, a host name as a `runner_id`), must each
  produce a finding of the expected rule at the injected path. A rule that stops firing fails its case.
- The side log holds no path, e-mail address, dotted host name (`build-box-3.internal`), long hex id, IPv4 address, AWS access-key id or `Bearer` token, and leaky copies are refused. The recorder applies the same rule before it writes the log. A single-label host name reads like a word and is not refused, nor is an opaque token without one of those shapes.
- The trace has the expected calls (three `assign`s, no `handoff`), approval, parties and legal
  run lifecycles; the side log holds the one `send_message`, right before the pace change.
- The recorder's output step is run: a leaky trace or side log writes neither file, and the
  `send_message` frames are split off only when they match the side log.
- The page and its row builder are static readers (no stream client, no external resource).
  The page's DOM writes are checked against an allow-list: `textContent`, `className`,
  `disabled` and `setAttribute("data-kind", ...)` only, with a negative control for each refused
  sink (`insertAdjacentHTML`, `DOMParser`, `srcdoc` and others). This is a static check of the
  page's own code. The row builder and the page are run under `node` (required on the gated
  CI leg), and the node suite pins all 28 rows.
