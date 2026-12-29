# Event-Driven Architecture

## Overview

CAO uses an event-driven architecture for terminal output processing, status detection, and inbox message delivery. Terminal output streams through a pipeline of components connected by an in-process pub/sub event bus.

## Architecture

```
┌───────────────────┐  publish    ┌──────────────────────────┐  subscribe  ┌─────────────┐
│ FifoReader        │────────────▶│        EVENT BUS         │────────────▶│ LogWriter   │
│ (thread)          │  terminal.  │                          │  terminal.  │ (async)     │
│                   │  {id}.      │  pub/sub with wildcard   │  {id}.      │             │
│ tmux pipe-pane    │  output     │  topic matching          │  output     │ writes to   │
│  ▼ Named FIFO     │             │                          │             │ log files   │
│  ▼ os.read()      │             │                          │             └─────────────┘
└───────────────────┘             │                          │
                                  │                          │  subscribe  ┌───────────────┐
                                  │                          │────────────▶│ StatusMonitor │
                                  │                          │  terminal.  │ (async)       │
                                  │                          │  {id}.      │               │
                                  │                          │  output     │ rolling buffer│
                                  │                          │             │ + detection   │
                                  │                          │◀────────────│               │
                                  │                          │  publish    └───────────────┘
                                  │                          │  terminal.
                                  │                          │  {id}.
                                  │                          │  status
                                  │                          │
                                  │                          │  subscribe  ┌─────────────┐
                                  │                          │────────────▶│InboxService │
                                  │                          │  terminal.  │ (async)     │
                                  │                          │  {id}.      │             │
                                  │                          │  status     │ delivers    │
                                  └──────────────────────────┘             │ messages    │
                                                                           └─────────────┘
```

```mermaid
graph LR
    subgraph FifoReader ["FifoReader (thread)"]
        FR1[tmux pipe-pane]
        FR2[Named FIFO]
        FR3[os.read]
        FR1 --> FR2 --> FR3
    end

    EB["EVENT BUS — pub/sub with wildcard topic matching"]

    subgraph LogWriter ["LogWriter (async)"]
        LW[writes to log files]
    end

    subgraph StatusMonitor ["StatusMonitor (async)"]
        SM[rolling buffer + detection]
    end

    subgraph InboxService ["InboxService (async)"]
        IS[delivers messages]
    end

    FifoReader -- "terminal.{id}.output" --> EB
    EB -- "terminal.{id}.output" --> LogWriter
    EB -- "terminal.{id}.output" --> StatusMonitor
    StatusMonitor -- "terminal.{id}.status" --> EB
    EB -- "terminal.{id}.status" --> InboxService
```

All inter-service communication flows through the event bus. No service calls another service directly for event processing — the bus is the sole brokering mechanism.

## Event Bus (`services/event_bus.py`)

The event bus is the **central brokering mechanism** that connects all publishers and consumers. It implements an in-process pub/sub router with wildcard topic matching, thread-safe publishing, and async consumption via `asyncio.Queue`.

Every component in the pipeline communicates exclusively through the event bus — publishers never call consumers directly. This decouples components, allows new consumers to be added without modifying publishers, and ensures a clear data flow through the system.

**Topics:**

| Topic | Publisher | Consumers |
|-------|----------|-----------|
| `terminal.{id}.output` | FifoReader | StatusMonitor, LogWriter |
| `terminal.{id}.status` | StatusMonitor | InboxService |

**Subscription patterns:**

- Exact: `terminal.abc12345.output`
- Wildcard: `terminal.*.output` (matches any terminal ID)

**Thread safety:** Publishers call `bus.publish()` from any thread. The event bus uses `loop.call_soon_threadsafe()` to dispatch events into the asyncio event loop registered at startup via `bus.set_loop()`.

## Component Roles

Each service has a clearly defined role as a **publisher**, **consumer**, or **both**:

| Component | Role | Subscribes To | Publishes To |
|-----------|------|---------------|--------------|
| **FifoReader** | Publisher only | — (reads from OS FIFO) | `terminal.{id}.output` |
| **StatusMonitor** | Publisher + Consumer | `terminal.*.output` | `terminal.{id}.status` |
| **LogWriter** | Consumer only | `terminal.*.output` | — |
| **InboxService** | Consumer only | `terminal.*.status` | — (delivers via `send_input`) |

- **Pure publishers** (FifoReader) are the data sources that inject events into the bus.
- **Pure consumers** (LogWriter, InboxService) react to events and perform side effects (writing logs, delivering messages).
- **Publisher + Consumer** (StatusMonitor) transforms events: it consumes raw output, derives status, and publishes status change events for downstream consumers.

> **Warning: Threading and event loop discipline.** Publisher and consumer implementations must take great care when managing threading. The FifoReader runs in a dedicated OS thread (blocking `os.read` on the FIFO) and publishes into the asyncio loop via `call_soon_threadsafe`. All consumers (`StatusMonitor`, `LogWriter`, `InboxService`) run as asyncio tasks on the main event loop. Consumer `run()` methods must **always yield back to the event loop** (via `await queue.get()`) and avoid long-running synchronous operations that would block other consumers from processing events. If a consumer needs to perform blocking I/O, it should offload to a thread pool via `asyncio.to_thread()`.

## Components

### FIFO Reader (`services/fifo_reader.py`) — Publisher

Creates a named pipe (FIFO) per terminal and starts a daemon reader thread. tmux's `pipe-pane` writes terminal output to the FIFO; the reader reads 4KB chunks and publishes `terminal.{id}.output` events.

Chunks are **coalesced** before publishing (`_COALESCE_WINDOW = 50ms`). TUI providers like kiro-cli animate a spinner at ~10 fps and each frame is a separate FIFO write — publishing one event per raw read would overflow the shared 1024-slot async queue and drop worker state transitions along with the animation noise. Batching every 50ms of chunks into one event reduces publish rate ~20x during bursts while staying well under StatusMonitor's 200ms quiescence debounce, so status detection is unaffected. A hard cap of 64KB per batch prevents unbounded growth during heavy sustained bursts (e.g. streaming LLM output). Pending bytes flush automatically when the writer goes idle (select returns nothing), so a paused writer never strands data.

### Status Monitor (`services/status_monitor.py`) — Publisher + Consumer

Subscribes to `terminal.*.output`. Accumulates output into a rolling buffer (`state_buffer_max` server setting, 32KB by default, see `docs/configuration.md`) per terminal, detects status via the registered provider (returning `UNKNOWN` until a provider is registered for the terminal), and publishes `terminal.{id}.status` on change. Also the source of truth for current terminal status.

Rendered-screen detection (`CAO_PYTE_STATUS`, on by default for providers that opt in via
`supports_screen_detection`) runs on two edges: the rising edge, when output resumes after a quiet
period, and quiescence, when no chunk has arrived for `PYTE_QUIESCENCE_DELAY_S` (0.2 s). Detection
never runs mid-burst, which is what keeps half-drawn frames from flapping the status. A TUI that
repaints a spinner every second never goes quiescent, though, so under edge-only detection a Codex
worker read IDLE for its whole turn: the rising-edge frame still showed the previous ready state and
nothing ran again until the turn ended. While a terminal is bursting and has not yet been seen
PROCESSING, the monitor therefore probes the composited screen at most every
`PYTE_MIDBURST_PROBE_S` (1.0 s, env `CAO_PYTE_MIDBURST_PROBE_S`) and applies **only** a PROCESSING
verdict from such a frame; ready statuses still wait for quiescence, and the sticky-latch rules are
unchanged.

The probe asks `probe_processing_from_screen()`, a side-effect-free predicate, and only of providers
that opt in with `supports_midburst_processing_probe` (Codex today). It deliberately does not call
the full detector: discarding a non-PROCESSING verdict would not undo the turn bookkeeping some
detectors commit while reaching it, and a half-drawn frame is exactly where that bookkeeping is
wrong. Providers that do not opt in keep edge-only detection.

The per-poll PROCESSING re-check in `get_status()` has a sibling opt-in,
`status_recheck_uses_screen` (Codex and Claude Code today): the provider is re-read from the
composited screen instead of the raw rolling buffer, and the verdict is reused until new output
lands (`_redetect`). Everyone else keeps the raw re-check. A provider whose `get_status()` does
not read the buffer sets `status_recheck_on_empty_buffer` (Vibe today), so the re-check also runs
while the buffer is empty, as it is right after `dispatch_input` clears it.

Three terms for the rules below. The *output generation* is a counter that goes up with new output. The
*stamp* of a status is the output generation at which the terminal earned it: a caller takes a status as
the answer to its message only if the stamp is above the generation at the send (`status_observation`).
The *PROCESSING arm* (`_allow_processing_revert`) is set by each input and lets the next PROCESSING
replace a ready status, which is otherwise sticky.

A message sent while a turn runs can meet that turn's end: the agent wrote it before the paste
arrived, and the monitor reads it after `notify_input_sent`. Taken as the message's result, it would
use up the PROCESSING arm and read COMPLETED for the whole next turn. So after `dispatch_input` sends
to a terminal seen PROCESSING, the first IDLE or COMPLETED is held for `TURN_END_SETTLE_S` (2 s, from
the later of that end and the message's Enter) and the status stays PROCESSING. If PROCESSING is
detected after the Enter, the held end was the old turn's: it is discarded, and the new turn's own end
is not held. When the old end and the new start arrive in one burst, no detection sees that
PROCESSING, so the new turn's end can also wait up to 2 s, on any provider. If no new turn shows in
the window, CAO treats the message as queued into the running turn: the terminal is read again and its
status applied. It can also be a swallowed Enter, or an agent slower than 2 s, whose turn then reads as
finished too early. ERROR and WAITING_USER_ANSWER are never held and end the hold. Sends and key
presses to a ready terminal behave as without this rule.

IDLE or COMPLETED is applied in two ways only:

- **From a read that shows it**, with the output generation of that read.
- **From the held end, while no new turn was seen.** This happens when the read after the window shows no
  status, fails, or is outdated by newer output, for 1 s of retries.

The status is the latest reading, but the stamp comes from the first one, as long as no PROCESSING was
read in between. A repaint of the old end after another message is therefore no answer
to that message. A new turn whose work and end arrive in one burst keeps the first stamp too.

Once the new turn was seen, neither elapsed time nor a screen without a status ends it. Any frame that
reads busy inside the window looks like a new turn, so if nothing follows it, the terminal stays
PROCESSING. When something polls, the existing pane capture for a stale PROCESSING
(`_fresh_capture_pane_status`) corrects it for each provider that sets `supports_screen_detection`,
`supports_direct_status_probe` or `supports_stale_processing_capture`. OMP is an exception while its
last OSC 7501 report is `working`: that report outranks the screen, and a capture does not contain it
(`test_a_pane_capture_corrects_a_stray_busy_frame_unless_omp_reported_working`). Every other provider
waits for the next output that reads ready.

What else can happen during the hold:

- **Another message or key press during the hold** carries the held end over and restarts the window. A
  read that began before it is not applied after it. The window opens at the message's last Enter, and
  the hold stays open until the pane write, however long the send takes to prepare.
- **A timer runs the check.** With a running event loop, event consumers need no poll. With no running
  loop the end waits for the next status read.
- **A re-attach during the window** keeps the hold. The status reads UNKNOWN, as after any re-attach,
  until the end is applied or PROCESSING is detected.

Everything that reads the status after a send to a busy terminal sees the delay: the inbox, delegation
callbacks, `cao session send --wait` and `GET /terminals/{id}`. Submit confirmation allows 8 s, which
is longer than the window and its retries.

Two buffer-reset primitives with different semantics:

- **`reset_buffer(terminal_id)`** — clears the rolling byte buffer AND wipes `_last_status` and the `_allow_processing_revert` arm. Used by providers that relaunch a different CLI mode on the same `terminal_id` (e.g. Kiro's TUI → `--legacy-ui` fallback), where past status is deliberately forgotten.
- **`clear_rolling_buffer(terminal_id)`** — clears ONLY the byte buffer, preserving `_last_status` and the arm. Used by `terminal_service.send_input` to drop stale pre-task idle placeholders (kiro-cli 2.11's TUI keeps `"ask a question or describe a task"` in the raw buffer at all times) without wiping the sticky-latch arm that `notify_input_sent` just set. Without this distinction, the buffer clear would silently consume the arm and the subsequent IDLE→PROCESSING transition would be latch-blocked.

### Log Writer (`services/log_writer.py`) — Consumer

Subscribes to `terminal.*.output`. Appends chunks to per-terminal log files (`~/.cao/logs/terminal/{id}.log`) for debugging.

### Inbox Service (`services/inbox_service.py`) — Consumer

Subscribes to `terminal.*.status`. On IDLE or COMPLETED, delivers the oldest pending inbox message to the terminal via `send_input` and updates the message status in the database.

## Startup & Shutdown

During server startup (`api/main.py` lifespan):

1. Register the asyncio event loop with the event bus: `bus.set_loop(loop)`
2. Start consumer tasks: `StatusMonitor.run()`, `LogWriter.run()`, `InboxService.run()`

During shutdown:

1. Cancel all consumer tasks
2. `asyncio.gather()` with `return_exceptions=True` to wait for clean exit

FIFO readers are started/stopped per-terminal by `terminal_service` during create/delete operations.
