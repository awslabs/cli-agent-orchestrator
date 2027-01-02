# API Overview

The default base URL is `http://localhost:9889`.

This page maps the public API by family and gives representative requests.
When `cao-server` is running, its generated FastAPI OpenAPI schema and schema
UI are the exhaustive contract for individual HTTP operations. OpenAPI does
not describe WebSocket behavior; the PTY WebSocket contract is documented
below.

## Representative HTTP usage

```bash
curl http://localhost:9889/health
curl http://localhost:9889/sessions
curl http://localhost:9889/agents/providers
```

HTTP errors use standard status codes and generally return a JSON `detail`
field. Authentication and network behavior depend on server configuration;
see [Configuration](configuration.md) and [Security](../SECURITY.md).

Handled responses carry an `X-Server-Time` header: the server's wall clock as
an offset-aware ISO-8601 timestamp (an unhandled-exception 500 raised past the
middleware stack does not). A browser client that renders relative
times from server timestamps can measure its clock skew against it once and
correct for it (WSL2 hosts have been observed hours adrift from the Windows
browser next to them). The header is listed in `Access-Control-Expose-Headers`,
so a page on another allowed origin (the Vite dev server, a configured
`CAO_CORS_ORIGINS` deployment) can read it; without that a browser hides
non-safelisted headers from `fetch`. It is informational; clients that ignore it are
unaffected.

## HTTP route families

### Health and auth discovery

- `GET /health` reports service health. Its `features` list names capabilities a
  peer node can rely on; `delegation_ceiling` means this node bounds created
  terminals by the caller's delegation ceiling and honours `caller_ceiling` (see
  [Tool Restrictions](tool-restrictions.md#cross-provider-inheritance)).
  Its `instance_label` is the operator's name for this server
  (`CAO_INSTANCE_LABEL`, null when unset), which the web UI shows in its header.
  `provider_init_timeout` is the init budget this server applies, and
  `start_allowance_seconds` is how long a client should wait for `POST /sessions`
  without a profile override of it (`utils/init_allowance.py` `init_allowance`, the
  budget `cao launch` and the MCP servers wait; 430 s at the default 60 s). Releases after
  CAO 2.8.0 report it; 2.8.0 and earlier do not.
- `GET /.well-known/oauth-protected-resource` publishes OAuth protected
  resource metadata when applicable.

### Events and AG-UI

- `/events` and `/events/history` expose the live MCP Apps event ring; `GET /journal`
  reads the independent durable timeline with an exclusive `after` sequence cursor,
  `next_after` and `truncated`. See [event-store.md](event-store.md).
- `GET /needs-you` is one read-only list of what is waiting for a person, oldest first
  (read scope, like `GET /journal`). It returns `{"items": [...]}` and has no limit or paging.
  An item is metadata only: it never carries a prompt, an answer, an input or a plan.
  **A client must skip a `kind` it doesn't know**, because new kinds can be added. Three kinds are
  always on, and the backlog's two are off by default:
  - `worker_question`: a terminal whose current status reading (see below for each backend) is
    `waiting_user_answer`. The list
    never re-detects a status, reads a pane or runs a command. Where the status comes from
    depends on the backend:
    - **tmux:** the status monitor's last reading (its cache). A terminal whose cached status is
      stale (for example a `processing` that was never re-detected, or a server that has
      restarted and not yet read the pane) is missing until the monitor reads it again. The rows
      of `launch_status_events` are deliberately not used here: they are a log the monitor writes
      from a queue, and after a restart the last row can be hours old for a pane that was
      answered while the server was down.
    - **Herdr and Herdr app:** nothing feeds the monitor's cache, so the status is the newest
      `launch_status_events` row of the terminal's current launch, which both Herdr services write
      whenever the pane's reported state changes between working, blocked, done and idle. A pane
      Herdr cannot identify (it reports `unknown`, for example a launch wrapped in `podman exec` or
      `docker exec`) gets no row and is never listed, even when `GET /terminals/{terminal_id}` reads
      `waiting_user_answer` from its screen. A move to a state CAO does not map (`unknown`, or
      `error` on Herdr app) writes no row, so the previous row stays in force. A row from an
      earlier launch of the same terminal id never counts. A status change CAO never heard about,
      or whose row failed to write, leaves the previous row in force: a pane answered during the
      gap stays listed, and one that became blocked during it is missing, until the pane's next
      status event. After a `cao-server` restart, Herdr writes each managed pane's current status
      again when it reconnects and can read a snapshot, so a stale row is replaced; without a
      snapshot it writes nothing. Herdr app does not rewrite statuses, and a pane answered while
      the server was down stays listed until its next event. Terminals left from a different
      backend are judged by the current one.

    Its keys are `kind`, `id` (the terminal id) and `waiting_since`.
    **`waiting_since` is approximate.** It is the first row of the latest unbroken run of
    `waiting_user_answer` rows in `launch_status_events`, counting only rows written since the
    terminal's current launch, so a reused terminal id does not inherit an old wait. The time
    can be wrong in two directions.

    **Too early.** The wait computed from it is too long, so the real wait is at most that long.
    Two causes:

    - a status write was lost (a failed write is not retried), so the next question joins the
      earlier run;
    - an answer was followed at once by a new question, so no other status was recorded between
      them.

    **Too late, or `null`.** The wait computed from it is too short, so the real wait is at least
    that long. The cause is a server restart whose first reading is another status, such as
    `unknown`, which breaks the run and starts the time again at the later row.

    After a restart whose first reading is `waiting_user_answer` again the time is expected to be
    kept; that is inferred from the code, not checked on a live server.
    `waiting_since` is `null` when the newest recorded status is not `waiting_user_answer` (the
    live status can run ahead of the recorded one), or when no waiting row is left in the window.
    The terminal is still listed.
  - `plan_approval`: a script plan that was refused and has no row in `workflow_plan_approval`.
    Its keys are `kind`, `id` (the `plan_id`), `waiting_since` (the first refusal),
    `workflow_name` and `last_requested_at`. Plan items are listed only while workflow approval is
    required: when it is turned off nothing waits for a person and none is listed, and the stored
    requests show again if it is turned back on. A request stays listed after its script is edited
    (the edit has a new `plan_id`) or deleted. There is no way to dismiss one yet; dismissal is
    planned for a later change. See [Plan approval](workflows.md#plan-approval-script-tier).
  - `unconfirmed_messages`: a terminal whose inbox messages may not have arrived. Several were
    typed together and it has shown no work since, or typing them failed half way, or messages
    that were not typed could not be queued again, or a message whose delivery failed could not
    be marked as failed. The last two can happen on every backend. Its keys are `kind`, `id`
    (the terminal id) and `waiting_since` (the time of the attempt). The list is kept in memory,
    so it is empty after a restart.
    [Messages Typed Together](inbox-delivery.md#messages-typed-together) says when a terminal
    leaves the list.
  - `backlog_item` and `backlog_workplace`: what waits for a person in the
    [backlog](backlog.md#what-needs-you), for every workplace. They are listed only while wakes
    are active and `backlog.wake.needs_you_feed` is `true`; otherwise the backlog isn't read.
    Their keys are `kind`, `id` and `waiting_since`. The `id` is
    `backlog:<workplace>:<item id>:<reason>`, without the item id for a `backlog_workplace`. A
    group that waits for approval is one item. Its `id` has `group-` and a short digest of the
    group's name in place of the item id, so it stays the same until the whole group is approved,
    while `waiting_since` is that of the oldest item that is left. An `id` has no title, key or
    group name. For those and for the command to run, use `cao backlog needs-you`. In a dry run a
    `late` item is listed too, without the `simulated` mark. The rows are only for a request that
    the backlog's own read routes accept ([direct connection](backlog.md#authorization-and-roots));
    any other request gets the list as if the setting were off.

  Items with no recorded time come last, and equal times are ordered by `kind`, then `id`. If a
  source cannot be read the route answers `503` rather than a shorter list.
- `GET`/`POST /agui/v1/stream` serve the sessions and terminals this server can
  see as an AG-UI 1.0 run, and `/agui/v1/emit_ui` takes generative UI input. `POST /agui/v1/run` is the run
  plane for approval interrupts, and `GET /agui/v1/capabilities` returns its
  AG-UI 1.0 `AgentCapabilities`.

See [AG-UI](agui.md) for enablement, event shapes, and privacy boundaries.

### Task records (opt-in)

With `tasks.enabled: true`, task routes include:

- `GET /tasks` lists tasks; `POST /tasks?caller_id=ID` creates a draft with
  `title`, `expected_output`, `working_directory`, optional `depends_on` and
  optional `correlation` (short workflow/session identifiers).
- `GET /tasks/{task_id}` reads one task.
- `POST /tasks/{task_id}/approve` (`check`, optional `version`),
  `/dependencies` (`depends_on`, optional `version`), `/check-change` (`check`),
  `/hold` and `/cancel` require the owner.
- `POST /tasks/{task_id}/evaluate` allows the owner or assignee.
- `POST /tasks/{task_id}/status` allows the assignee and takes `worker_status`,
  optional `evidence` and `version`.

The `/hold`, `/cancel` and `/evaluate` routes take no state override; requests
carrying `state` (including `done`) are rejected with 422.
`POST /sessions/{name}/terminals` takes an optional `task_id` in the JSON body;
linking requires a ready task owned by its `caller_id`. Tools `task_create`,
`task_get`, `task_report_status`, and optional `task_id` on `assign` appear only
when enabled at MCP startup. There is intentionally no route or tool for
acceptance or directly setting `done`; use `cao task accept` from a local CLI.
Task actors are taken from the HTTP `caller_id` query parameter and checked
only for a live terminal, as with existing delegation. Until #774 binds the
caller, an adversarial local caller may act as any live terminal. Task creation
requires a workdir inside the creating terminal's workdir; `/` and the OS home
directory are refused. A keyed assign retry returns the existing linked worker.

### Manual backlog (opt-in)

The backlog requires `backlog.enabled: true` and `tasks.enabled: true` at
server start. With only backlog enabled, only the scoped diagnostic status
route is mounted. See [manual backlog](backlog.md) for authorization, request
shapes, and projection rules.

In this table, `WPATH` is `/backlog/workplaces/{workplace}`.

| Method | Path | Result |
|---|---|---|
| GET | `/backlog/status` | Activation or `?workplace=SLUG` refresh status |
| GET | `/backlog/workplaces` | The registered workplaces by name, as `{"workplaces": [{"slug": ...}]}` |
| POST | `/backlog/workplaces` | Register the supplied `slug` and `root` |
| GET | `WPATH` | Workplace registration |
| GET | `WPATH/github` | Stored [GitHub facts](backlog.md#github-checks), wanted PRs and stuck items |
| GET | `WPATH/overview` | [Every open item with what it waits for](#backlog-overview), and the last 10 done |
| GET | `WPATH/items` | Projected items, with optional `key`, `state`, `after`, and `limit` |
| GET | `WPATH/items/{item_id}` | One item and its check receipt |
| GET | `WPATH/items/{item_id}/history` | Item metadata events with an `after` cursor and `limit` |
| POST | `WPATH/requests` | Append typed intent using `Idempotency-Key` |
| GET | `WPATH/requests/{request_id}` | Inspect the durable request outcome |
| POST | `WPATH/items/{item_id}/accept` | Submit acceptance with `check_hash` and `Idempotency-Key` |
| POST | `WPATH/refresh` | Run a server-side refresh and return its receipt |

With `backlog.attempts.enabled` active (see [external attempts](backlog.md#external-attempts)),
two read routes are added, and `POST WPATH/requests` also takes the operator-only
`observe_attempt` and `close_attempt` kinds. Item lists then accept `state=working`.

| Method | Path | Result |
|---|---|---|
| GET | `WPATH/items/{item_id}/attempts` | The item's attempts, newest first, with an `after` attempt ID cursor and `limit` |
| GET | `WPATH/attempts/{attempt_id}` | One attempt: kind, status, reasons, times, reference and generation |

Attempts also add the [conductor and start](backlog.md#conductor) routes:

| Method | Path | Result |
|---|---|---|
| POST | `WPATH/items/{item_id}/start?caller_id=` | The bound conductor starts a task-linked attempt: 201, 200 on replay, 409 refusal, 403 |
| GET | `WPATH/conductor` | The binding, its `conductor` state, `untagged_workers` and `orphan_tasks` |
| GET | `WPATH/conductor/candidates` | Up to 50 live root terminals with `total`, for the local operator only |
| PUT | `WPATH/conductor` | Bind by `session` or `terminal_id`: 202 pending, 409 with the terminal list |
| DELETE | `WPATH/conductor` | Clear the binding: 202 pending |

With `backlog.wake.mode` set to `"dry_run"` or `"on"` (see [wakes](backlog.md#wakes)), three
read routes and the claim are added. Items in the list and `show` also gain `late` (null, or
`reason`, `since` and `simulated`).

| Method | Path | Result |
|---|---|---|
| GET | `WPATH/wakes` | The wake ledger, newest first, with its items, an `after` cursor and `limit` (1–200) |
| GET | `WPATH/wakes/preview` | Each ready item's wake decision and the items the next pass or claim would pick in `would_send` |
| POST | `WPATH/wakes/claim?caller_id=` | [Ready work for the bound conductor](backlog.md#handing-work-to-the-conductor), once: `wake_id`, `items` and `text`. `{"items": []}` for any other caller or when there is none, with `"reason": "busy"`, `"reason": "error"` (the claim failed) or `"mode": "dry_run"` where that is why. Needs an `Idempotency-Key`; a repeated key gets the first answer. 400 for a bad key, 403 unless called directly from this machine |
| POST | `WPATH/wakes/withdraw` | Only with `backlog.wake.message` on: takes back the [message](backlog.md#waking-an-idle-conductor) that waits to be typed. `{"withdrawn": true, "wake_id": ...}`, or `false` and null when none waits. 403 for a request with a `caller_id`, or one that is not from the local operator |
| GET | `WPATH/needs-you` | [What waits for a person](backlog.md#what-needs-you) in this workplace, as `{"items": [...]}` |

`GET WPATH/needs-you?user_holds=true` lists every active user hold for
`cao backlog answer`, as
`{"user_holds": true, "items": [{"key": ..., "title": ..., "hold_id": ..., "ask": ...}]}`.
The read requires direct local operator access and refuses a request with
`caller_id`. The CLI sends a confirmed release through `POST WPATH/requests`.
When wakes are `on` or `dry_run`, releasing a user hold requires the local operator.

Without a live conductor binding, workplace status has `wake.conductor_gate`
of `unbound`, `ended` or `missing` and `wake.conductor_action` with the binding command.

With attempts active, `GET /backlog/status` adds `attempts` (`effective` or
`read_only`), and workplace status adds `live_attempts` and `heavy_live`. An
out-of-range setting reports `"attempts": "invalid_settings"` and otherwise
behaves as attempts off.

With `backlog.mcp.enabled` also true (see [agents and MCP](backlog.md#agents-and-mcp)),
`POST WPATH/requests` takes `?caller_id=` for agent requests, the server checks the
caller's role before writing anything (403 otherwise), and `GET /backlog/status` adds
`"agents": "effective"`. `cao-mcp-server` then registers `backlog_list`, `backlog_get`,
`backlog_request` and `backlog_start`. With attempts effective and the flag off, a request
or accept that carries `caller_id` gets 403 `backlog agent requests are off` and writes
nothing.

The item routes use opaque item UUIDs. Resolve display keys with the exact
`key` list filter. The `park` request takes `key` and a reason up to 160 characters.
The `unpark` request takes `key`. New requests return 202 pending. A replay returns the
stored receipt: 202 while the request is still pending, and 200 once it is
applied or rejected. An incompatible replay or stale refresh returns 409.

#### Backlog overview

`GET WPATH/overview` is for a page that shows the open items and refreshes often. One read
transaction builds the answer, so its counts and rows agree. It writes nothing, and it takes the
access rule of the other backlog reads: the same readers, with the same scopes, as the single item.

| Field | Meaning |
|---|---|
| `workplace`, `computed_at`, `counts` | The name, when the last refresh ran (epoch ms, or null before the first), and the number of items per state |
| `needs_you` | Everything that waits for the user, with no cap |
| `open` | Up to 500 items that are not `done` or `cancelled`, highest priority first, then by key |
| `open_truncated` | True when there are more open items than that. `counts` is always complete |
| `done` | The last 10 done items, newest first: `item_id`, `key`, `title` and `done_at` |

Each open item has `item_id`, `key`, `title`, `group`, `state`, `rule`, `ready_since` and
`park_reason` as the single item shows them, and:

| Field | Meaning |
|---|---|
| `since` | When the item got its current `rule` (epoch ms) |
| `ask` | What its check asks the local operator to accept, or null |
| `dependencies`, `dependency_count` | The first 5 prerequisites that aren't done, as `key` and `title`, and how many there are |
| `holds`, `hold_count` | The first 5 active holds, as the single item shows them, and how many there are |
| `pull_requests` | For `github_pending` and `ci_repo_wide`, the pull requests that its check names, as `repo` and `pr`. Otherwise empty |
| `attempt` | The live attempt's `kind`, `status`, `opened_at` and `assigned_at` (null before a worker has the task), or null |
| `agent` | The worker's `terminal_id` and `profile`, while the task is still assigned to the worker that CAO verified and its launch is live. Otherwise null |
| `late` | Only while [wakes](backlog.md#late-items) are active: as in the item list |

`needs_you` has the rows of [`needs-you`](backlog.md#what-needs-you), in the same order, without the
late items: their own rows show `late`. It is there with wakes off too, without the reasons that
only a wake pass finds. A row for an item also has its `title`, and:

| Field | Meaning |
|---|---|
| `ask` | For `person_accept`, what the check asks |
| `approves` | For `approval_required`, how many items the approval covers |
| `without_check` | For `approval_required`, the title of a covered item that has no check, or null. The server refuses the approval until it has one |

A row has an `action` only if the server would accept that command from this reader. The local
operator gets every command, except an approval that `without_check` blocks. With an identity
provider, a login gets only the `release` of a hold that it filed itself, and only with write or
admin scope. All its other rows come without `action`: the server takes a release from the filer or
the local operator, and the other commands from the local operator only.

The caps are 500 items in `open`, 5 `dependencies` and 5 `holds` on each of them, and 10 items in
`done`. `needs_you` has no cap, so the answer grows with what waits for the user. It can also show
a hold on the user that the single item leaves out, because that read stops at 200 holds.

Titles, asks, reasons, groups and hold texts were written by people or agents. Show them as
plain text.

### Profiles, providers, and settings

- `POST /ephemeral-agents` creates and stores an opt-in, [ephemeral agent](ephemeral-agents.md).
- `POST /ephemeral-agents/{name}/claim?caller_id=<creator-terminal-id>` claims it under a lease,
  rechecks policy and finalizes the profile. Its body accepts optional `idempotency_key`,
  `claim_id` and `model`; per-call models refuse. It returns the claim, provider and stored tools,
  and `provider_auto` (whether the spec declared `provider: "auto"`), or a matching launched
  terminal with `replayed: true`.
- `POST /sessions/{session}/terminals` launches it with `agent_profile`, `caller_id`, `provider`
  and optional `claim_id` query parameters. Claims are 32 lowercase hexadecimal characters.
  `POST /sessions` has no claim parameter. Its optional `caller_id` (sent by `cao launch` inside
  a terminal) lets the owner launch its own pending ephemeral name without a claim, as the
  in-session route does without `claim_id`. Another caller, or none, is refused with
  `not_owner`; a `caller_id` with no terminal row is refused with 403 before that. Collected names get `ephemeral_expired` (409); never-created names get
  `unknown_ephemeral` (404), including on `POST /sessions`.
- `POST /terminals/run-step` accepts `claim_id` for a newly created terminal; combining it with
  `reuse_terminal_id` gives 422. Policy refusals use `{kind: "ephemeral_policy", rule, message}`.
  `assign` and `handoff` launch creator-owned ephemeral names from the creator terminal.
- For a live script step, `POST /terminals/run-step` accepts `agent_spec` instead of `agent`
  (exactly one is required). `agent_spec` cannot be combined with `claim_id`,
  `reuse_terminal_id`, or `allowed_tools` (422); outside a live script step it
  refuses with `agent_spec_requires_script_step` (400). An ephemeral `caller_id`,
  run owner, or another ephemeral step terminal recorded for the named step
  refuses a declared child with `max_depth_exceeded` (400); the same step's
  own child is exempt so it can be re-executed. The check cannot identify an
  unrecorded step terminal or an omitted `caller_id`: a declared child with
  `execute_bash` can use its run/generation/step environment variables to POST
  `run-step` with `agent_spec` and no `caller_id`, using a new step id or its
  own exempt step id, to create another ephemeral. The default
  `ephemeral.workflow_tool_ceiling` (`fs_read`, `fs_list`) does not grant a
  shell. Do not grant `execute_bash` to declared helpers unless further
  ephemeral creation despite `max_depth=1` is acceptable.
- `GET /agents/profiles` and `GET /agents/profiles/{name}` list and inspect
  installed profiles. A profile's `params` declarations appear in the detail
  body: each one always carries `type` and `required`, and carries `default`,
  `description` and `enum` only when set, in declaration order. See
  [Workflow step params](agent-profile.md#workflow-step-params).
- `GET /agents/profiles/{name}/start-allowance` returns
  `{"provider_init_timeout": T, "start_allowance_seconds": N}` for a `POST /sessions`
  of that profile: T is the larger of the server's `provider_init_timeout` and the
  profile's own, and N is the client allowance at T (`utils/init_allowance.py`
  `profile_start_allowance`). A profile that is not installed gives the server's
  values; one that exists but cannot be loaded is a 400 (or a 500 for a read
  error), never the server-only bound. Requires `cao:read`, `cao:write`, or
  `cao:admin`. The CAO Shelf for Hermes sizes its Start wait from it. Releases
  after CAO 2.8.0 have it.
- `GET /agents/profiles/search` ranks installed, loadable profiles by capability
  using the same service as `cao profile find`.
- `GET /agents/profiles/templates` lists public template metadata (`name` and
  `description` only); internal template filesystem paths are never returned.
- `GET /agents/profiles/templates/{category}/{name}/schema` returns a template's
  JSON-Schema.
- `POST /agents/profiles/templates/validate` validates a config object against
  a template's JSON-Schema without writing a profile.
- `POST /agents/profiles/templates/preview` validates and renders a template to
  Markdown without writing a profile.
- `POST /agents/profiles/validate` validates a finished profile's frontmatter
  against the profile JSON-Schema plus CAO conventions, without writing
  anything. This is the HTTP equivalent of `cao profile validate`, and is
  distinct from `templates/validate`, which checks a template *config* against
  that template's own schema. Findings are severity-tagged (`error` or
  `warning`); only errors clear the `valid` flag, so warnings are advisory.
  The response also carries `params`, the profile's `params` block as the
  model reads it, so an editor can show the declarations without parsing
  YAML. Each declaration has the shape `GET /agents/profiles/{name}` returns,
  in declaration order. The text is read as written, so a `${VAR}`
  placeholder comes back as `${VAR}`. An empty block is `{}`. `params` is
  `null` when the frontmatter has no `params` key, when a finding is an error
  at `params` or below it, when an error stopped the checks before they
  finished the block, such as a document past the ceilings below, or when the
  block takes more than 64 KB as JSON. That limit stops YAML aliases from
  making the response much larger than the request. The block is built from
  the validated declarations, never from the parsed YAML.
- `GET /agents/profiles/schema` returns the agent profile JSON-Schema, so a
  client can render create and edit forms from the server's definition instead
  of duplicating the field list.
- `POST /agents/profiles/install` installs a profile. `source` is a bare
  profile name or an https:// URL. The optional `content` field (at most
  262,144 characters) carries a profile document the client read itself, the
  equivalent of `cao install ./agent.md`: `source` must then be a bare name,
  the file's stem, and the server stores and installs the submitted text. The
  server never reads a path the request names. The Web UI's Profiles tab uses
  this for **Install → From file…**, which installs one or more picked `.md`
  files. Requires `cao:write` or `cao:admin`.
- `POST /agents/profiles` creates a profile in the local store from a supplied
  document. Named distinctly from `install`, which takes a bare profile name, an
  https:// URL, or a client-read file rather than an authored document. The
  request carries `name`
  and `content`; the two identities of a profile, its storage key and its
  frontmatter `name`, must agree, so a mismatch is a 400 rather than a silent
  rename. A conflicting name returns 409. Requires `cao:write` or `cao:admin`.
- `PUT /agents/profiles/{name}` replaces an existing local-store profile and
  never creates one. A request naming a built-in or provider-managed profile
  returns 404 rather than writing a local file that would shadow the original.
  Requires `cao:write` or `cao:admin`.
- `DELETE /agents/profiles/{name}` removes a profile from the local store.
  Requires `cao:write` or `cao:admin`, the same guard as create and replace, so
  one credential covers the whole create/edit/delete cycle. Scopes are a flat
  set rather than a hierarchy, so requiring admin here would 403 a caller
  holding exactly `cao:write`. Built-ins are not deletable, for the same reason
  they are not replaceable.
- Both write routes run the profile validator on the exact submitted document
  before persisting anything, so an invalid profile never reaches disk. Errors
  reject the request with 400 and the findings attached; warnings do not block
  the write and are returned in the response so a client can surface them after
  a successful save.
- The validator rejects non-string mapping keys. A profile is written as YAML,
  which allows any scalar as a key, but the format is described by JSON Schema,
  where object keys are strings. Without this rule `mcpServers: {1: {...}}`
  validates clean and persists, then fails to load, since the model requires
  string keys. Note YAML also auto-types an unquoted date, so `2026-01-01:` is a
  date key rather than a string; quote such keys.
- A document is rejected up front if it cannot safely be handed to the steps that
  follow, on any of three grounds: how large it renders, how deeply it nests, or
  whether it contains a cycle. The reason is that YAML anchors decouple a
  document's rendered size from its byte count, and the schema step interpolates a
  rendering of an offending value into every error message it builds. Chained
  anchors multiply structure, and aliasing one large scalar multiplies content, so
  a request under the 256 KB `content` cap can render to gigabytes either way. The
  ceilings are therefore in *rendered bytes*, the unit that cost is paid in: at
  most 1 MB, about 3.8x the largest request that can arrive and ~2060x the largest
  bundled profile's 485 bytes, and at most 64 levels of nesting (~21x). Exceeding
  either is itself an error and nothing further runs, since the later steps are
  what such a document is expensive in. A cycle is rejected rather than measured:
  it has no finite rendering, and the providers that consume a profile cannot
  serialize one, so accepting it would persist a document the runtime cannot
  install. Individual schema findings are also length-capped before they reach a
  response, which bounds the case where several fields each render a subtree.
- Within those bounds, containers already visited are skipped, so each offending
  mapping key is reported once, at the first path that reaches it. Note that
  differs from the schema step, which does not memoize and so reports a shared
  invalid value once per referencing path.
- An `mcpServers` entry must define either `command`, for a server CAO launches,
  or `url`, for a remote one whose `type` names its transport. The schema
  previously required `command` unconditionally, which made the write routes
  reject url-based servers that the runtime accepts and passes through to the
  provider unchanged. An entry defining neither is still rejected. `url` is the
  spelling `resolve_mcp_server_config` documents; an entry naming its endpoint
  under any other key satisfies neither branch and is rejected.
- Every 400 from the profile write and source routes uses one `detail` shape,
  `{"message", "errors"}`, so a client never has to switch on the type of
  `detail`. `errors` is empty for a failure that is not attributable to a field,
  but the key is always present. This covers rejected names as well as schema
  findings. 404 and 409 keep FastAPI's conventional bare-string `detail`, since
  the status code already discriminates and there are no findings to attach.
- `GET /agents/profiles/{name}/source` returns a profile's document exactly as
  stored. Use this, not `GET /agents/profiles/{name}`, when the document is
  going to be edited and written back: that route returns the *resolved*
  profile, having applied `${VAR}` substitution from the managed environment
  file to the raw text before parsing. Round-tripping a resolved document
  through a write would persist substituted values into a plaintext profile.
  Requires `cao:read`, `cao:write`, or `cao:admin`, the same guard the profile
  reads beside it now carry. Gating matters at least as much here as on the parsed
  route, because this one returns the stored bytes verbatim from every configured
  store, including documents that fail to parse.
- Template validation and preview require the selected template to include a
  `schema.json` file.
- `/agents/providers` reports provider availability.
- Every write to `settings.json` (`POST /settings/*`, the session label
  endpoint) is a locked read-modify-write published atomically, and it refuses
  to run over a `settings.json` that exists but cannot be read or parsed: the
  response is a `500` whose `detail` names the problem (never the server
  path), and the file is left untouched rather than replaced by the one
  section being written.
- `/settings/*` exposes supported agent-directory, skill-directory, and memory
  settings.

See [Agent Profiles](agent-profile.md) and
[Configuration](configuration.md).

- `GET /fs/dirs?path=` lists the subdirectories of one server-side folder
  (directory names only, never files or contents; hidden folders after the
  visible ones) for a folder picker, defaulting to the server user's home.
  It accepts the same operator-typed spellings `working_directory` accepts
  (see Sessions and terminals) but never creates anything, and it is
  read-scope gated like `GET /settings/agent-dirs`. Note what it discloses:
  child directory names for any path the server user can read, confined
  only by the path policy's blocked subtrees (`/etc`, `/proc`, `/sys`,
  `/dev`, `/root`, the system binary and library trees are refused at any
  depth, bar `/dev/shm`; `/` and `/tmp` themselves stay listable so a picker
  can descend through them). That is still stronger than the existence check
  `working_directory` already gives a caller, so under an auth-enabled
  deployment a read-scope token can enumerate the allowed tree; confine it
  to a root if that is your deployment shape.

### Skills

- `/skills/{name}` retrieves an installed skill.

See [Skills](skills.md) for discovery, installation, and catalog behavior.

### Sessions and terminals

- `/sessions*` creates, lists, inspects, and deletes sessions.
- `/sessions/{session_name}/terminals*` creates and lists session terminals. Each listed row also carries `status`, the last status the monitor applied (`null` when none has been observed). Unlike `GET /terminals/{id}` it does not re-detect, so a terminal that nothing polls can show `processing` after it went idle, until its status is next polled.
  The list is ordered oldest-first, and index 0 is the session's conductor —
  `cao session status`/`list` rely on that. Sort client-side on `last_active`
  if you need a different order.
- `/terminals/{terminal_id}*` inspects terminals, sends input or keys, reads
  output and working-directory state, exits providers, and deletes terminals.
- `GET /terminals/{terminal_id}` returns 404 only when the terminal has no stored
  row. A row that exists but cannot be read is a 500 whose `detail` names the
  terminal and the column, so do not treat it as a deleted terminal. That covers a
  JSON column that does not parse, a `last_active` that is not a timestamp, and a
  value the response model refuses. Some damaged values read as unset instead, and a
  few give a 500 without those names; both are listed below. For the first two, these routes under
  `/terminals/{terminal_id}` answer the same 500: `/output`, `/input`, `/key`,
  `/exit`, `/reattach`, `/siblings`, `/working-directory`, `/answer-options`,
  `/answer`, `/inbox/messages/read` and `DELETE`. `/ws` rejects the handshake with it.
  `/reattach` does so for any such column, even one it does not use itself, because
  reading the terminal's status afterwards needs the whole row.
  `initial_delivery` is the exception: a damaged one fails only the routes that return
  it, which are `GET /terminals/{terminal_id}` and the three `PATCH` routes below. CAO
  replaces a damaged `initial_delivery` when `cao-server` starts, when a create with
  the same idempotency key is repeated, or when a delivery that still runs ends.
  - What `GET /terminals/{terminal_id}` makes of a stored value depends on the column.
    SQL `NULL` always reads as unset (the field is `null`, no error), and so does JSON
    `null`, except in `initial_delivery`:

    | Column | Also reads as unset | Named 500 |
    |---|---|---|
    | `allowed_tools`, `group` | an empty string or empty BLOB | text or a BLOB that does not parse; JSON that is not a list of strings |
    | `metadata` | an empty string or empty BLOB | text or a BLOB that does not parse; JSON that is not an object |
    | `delegate_tools` | any BLOB, whatever it holds | text that does not parse, an empty string included; JSON that is not a list of strings |
    | `initial_delivery` | nothing else | text that does not parse, an empty string included; JSON that is not an object, `null` included; any BLOB |
    | `memory_briefing` | any BLOB, whatever it holds | text that does not parse, an empty string included; JSON that is not an object |
    | `deferred_init_failure` | any BLOB, whatever it holds; JSON that is not an object | text that does not parse, an empty string included |
    | `last_active` | nothing else | an empty string, any other text that is not a timestamp, a number, any BLOB |

    So a damaged value can hide: a terminal whose `deferred_init_failure` is a BLOB does
    not look failed.
  - `PATCH .../description`, `.../group` and `.../metadata` save the change, then
    answer 500 when a JSON column they did not just set does not parse, or when the
    response model refuses the row, so a 500 there does not mean that nothing changed. A damaged
    `last_active` is the exception for `group` and `metadata`: they answer 500
    without saving, and `detail` does not say which column is damaged. `description`
    saves in that case too.
  - These routes also answer 500, but do not name the column: `GET .../memory-context`
    for a damaged `last_active` (malformed JSON does not fail it), and `GET /sessions/{session_name}/terminals` and `GET /needs-you`
    for a damaged `last_active` or `deferred_init_failure` of any terminal they list
    (an empty `deferred_init_failure` reads as unset there). `GET /needs-you` sends no `detail` at all.
  - A few extreme values are still a 500, but `detail` does not name both the terminal
    and its column as above, or there is no `detail`:
    - A `last_active` with a UTC offset that moves it outside the years 1 to 9999, such as
      `0001-01-01 00:00:00+05:00`. Any other impossible date, such as year 10000 or
      month 13, gives the named error.
    - A value of type TEXT that is not valid UTF-8, in any column. SQLite cannot return the row,
      so `PATCH .../group` and `.../metadata` save nothing, and `GET /needs-you` answers 503.
      The same bytes stored as a BLOB follow the table above; in `last_active` they
      make `GET /needs-you` a 500 without `detail`, not a 503.
    - An object in `metadata`, `initial_delivery`, `deferred_init_failure` or `memory_briefing`
      nested too deep to send back but not too deep to parse (300 to 9,000 levels in a test on
      Python 3.12). It is a 500 without `detail` on the routes that send the column back.
      Deeper JSON (30,000 levels in the same test) does not parse, and gives the named error.
  - Some routes still answer 404 for malformed text in a row that exists:
    `POST .../inbox/messages` for `last_active` (a number or a BLOB there is a 500;
    either way no message is stored, so a worker cannot reply to a supervisor whose
    `last_active` is damaged), and `GET` and
    `DELETE /sessions/{session_name}` for `last_active` or `deferred_init_failure` of
    any terminal in the session. `/input`, `/exit` and `/output?mode=last` answer 404
    when the stored provider is unknown, or when the stored `engine` of a Kiro
    terminal is.
- `POST /terminals/{terminal_id}/reattach` (tmux) re-attaches a live terminal's
  output pipeline (FIFO reader, `pipe-pane`, status primed from the visible pane)
  without restarting the server, for a window whose pipe is gone, e.g. one an
  operator recreated by hand. A window with no `@cao_terminal_id` stamp is
  refused (409) unless `?adopt=true`, which stamps this terminal's id on it.
  Adoption works for window-spawned terminals only; a `spawn_mode=pane`
  terminal is refused (409). 404 means no terminal has that id.
  - A 409 raised before teardown (no stamp, a window that cannot be addressed
    by its recorded name, adoption refused) leaves the terminal's reader and
    status as they were. A 409 saying the previous reader did not stop, or that
    the re-attach failed after the reader was stopped, means the old reader is
    already stopping and unwatched: retry the call.
  - A 200 body carries `terminal_id`, `session_name`, `window_name`, `adopted`
    (whether this call stamped the window) and `primed` (whether a non-empty
    viewport was replayed to the status detector). `primed: false` means the
    pane was blank or unreadable, so status stays `unknown` until the agent
    writes output. The replay sets status from the current screen but does not
    count as the work of an input still pending: a delegation callback,
    `send --wait` and inbox pickup keep waiting for that input's own output.
- At startup the server re-attaches and primes every surviving stamped window
  (no adoption, and no reader to replace).
- Terminal responses carry `identity_verified`, whether a `kiro_cli` terminal's
  identity check has passed: `false` until it has (CAO refuses input to it
  meanwhile, whatever `status` says), `true` after, `null` for other providers
  and for Kiro terminals older than the record. See
  [Kiro CLI](kiro-cli.md).
- Terminal responses carry `launch_uid`, a random UUID for the launch that made
  the terminal. A terminal id can be used again later; a `launch_uid` never is.
  It is also in `GET /sessions/{session_name}/terminals`, in
  [Terminal lineage](#terminal-lineage) and in `cao session status`. It is
  `null` (unknown) for a terminal made before the field existed. CAO saves the
  launch in the same step as the terminal, before it starts the agent CLI. If it
  cannot save it, it does not start the agent, and the create answers `500` with
  `CAO could not save this launch in its database, so it did not start the agent:`
  and the database error, after the usual `Failed to create session:` or
  `Failed to create terminal:`.
- `GET /terminals/{terminal_id}` and the three `PATCH` routes carry `telemetry`, what
  arrived of the CLI's own telemetry: `{state, reason, records, gaps, gaps_unknown}`.
  `state` is always there, the other keys only when they apply. `gaps` is a list of
  `[first, last]` pairs of missing record numbers. The field is absent when telemetry
  is off now or was off when the terminal started. For the states, see
  [See what arrived](telemetry.md#see-what-arrived).
- Terminal responses carry `delegate_tools`, the terminal's recorded delegation
  ceiling. `POST /sessions/{session_name}/terminals` requires `caller_id` (403
  without it) and checks the requested `allowed_tools` (client string or profile
  resolution) against that caller's recorded ceiling, answering `403` when they
  exceed it; the message names the parent, the child, the exceeding tools and
  the remedy. An **operator** adding a terminal to an existing session (the Web
  UI's Add Agent button) uses `POST /sessions/{session_name}/terminals:operator`
  instead: same query parameters minus `caller_id`/`defer_init`, an optional
  `{"description": ...}` body, and the new terminal records the profile's
  declared ceiling exactly as `POST /sessions` does. It is a distinct sub-path
  so no existing request can land on it by accident, and it answers `400` when
  the request also names a caller (`caller_id`, `caller_ceiling`,
  `delegating_terminal_id`, or a body `env_vars` carrying
  `CAO_CALLBACK_TERMINAL_ID`). `POST /sessions?memory_manager=true` reports the
  sidecar's outcome on the response as `memory_manager`
  (`{"state": "scheduled" | "refused", "detail"}`); a primary whose ceiling does
  not cover the sidecar's `@cao-mcp-server, fs_read, fs_list` gets `refused` and
  no sidecar. A create's response may carry `launch_notes`, a list of strings for
  the operator; today only a Kiro v3 launch that the operator's
  `kiro.v3_allow_unverified_versions` opt-in admitted on a kiro-cli version still
  pending verification (provisional, #1167). It is never persisted and is `null`
  otherwise. `POST /sessions` and `POST /terminals/run-step` accept
  `caller_ceiling` in the JSON body for a caller on another node (remote
  `assign`/`handoff`); it is rejected together with a local `caller_id`, it is
  required when the body's `env_vars` carry `CAO_CALLBACK_TERMINAL_ID` (the
  remote-assign shape), and when that callback terminal has a local row the
  asserted ceiling must fit inside the row's. `caller_id` and `caller_ceiling`
  remain client assertions under the shared bearer (per-terminal credentials are
  tracked in [#965](https://github.com/awslabs/cli-agent-orchestrator/issues/965)); see
  [Tool Restrictions](tool-restrictions.md#cross-provider-inheritance) for what
  that does and does not guarantee.
- `POST /sessions` accepts an optional `launched_from_terminal_id` in the JSON body
  (at most 64 characters; a longer value is refused with 422): the
  `CAO_TERMINAL_ID` of the shell that asked for the launch, which `cao launch` and
  the ops MCP `launch_session` send. It is lineage only, recorded as the new
  launch's parent in `spawn_edges`; it is never a caller identity or a ceiling key,
  and it is ignored unless it names a local terminal.
- `POST /sessions` accepts an optional `stop_hook_workplace` in the JSON body, a workplace
  slug that `cao launch --workplace` sends. The new Claude Code agent then gets the
  [Stop hook](backlog.md#handing-work-to-the-conductor) for that workplace. The request is
  refused with 400 for another provider, for a launch that names a calling terminal
  (`caller_id`, `launched_from_terminal_id` or `caller_ceiling`), and when this install has
  no `cao-stop-hook` program.
- `POST /sessions` also accepts an optional `caller_id` query parameter, the terminal
  that ran `cao launch` (`cao launch` sends its `CAO_TERMINAL_ID`). It is recorded as
  the new terminal's creator, which lets that terminal `send_message` to it, and the
  caller's recorded delegation ceiling bounds the launch exactly as on
  `POST /sessions/{session_name}/terminals`: `403` when the requested tools exceed it
  or the caller has no row on this node, `400` together with a body `caller_ceiling`.
  Omitted, the launch is an operator launch and records the profile's declared
  ceiling. It is a client assertion under the shared bearer, like the other
  `caller_id`.
- A failed `POST /sessions` that answers `400`, `424` or `500` says why in response headers;
  the body is unchanged (`{"detail": "..."}`, and the `424` keeps its `terminal_id`).
  `X-CAO-Start-Reason: <code>` is sent on each of those except two, which send no
  `X-CAO-Start-*` header: the `400` for a `memory_pack` in the body (refused before any start
  is tried) and an ephemeral-policy refusal (its own `400` or `500` whose `detail` names the
  rule). The code is declared by the exception the
  failure raised (`utils/start_failure.py`), never read from the text:
  `name_taken` (a session with that name exists), `directory_missing` (the working directory
  is missing, not a folder, blocked or cannot be expanded), `provider_invalid`,
  `profile_missing` (the Kiro agent is not installed: CAO found no agent file, kiro-cli's
  fallback notice says the agent was "not found", or kiro-cli started another agent and said
  nothing else), `profile_not_loaded` (kiro-cli has the agent and did not load it: its notice
  says the agent needs upgrading or has an invalid config, the screen shows several agents'
  headers, or the session stayed in plan mode), `profile_refused` (a Kiro fallback agent), `identity_unconfirmed` (kiro-cli started, but its
  header did not confirm the agent), `provider_failed` (the CLI could not be started: the Kiro
  capability probe found no usable kiro-cli), `provider_not_ready` (the CLI started but did not
  become ready in time), `shell_not_ready` (the terminal's shell did not, so the CLI was not
  started) and `unknown`. The provider reasons add `X-CAO-Start-Provider: <provider type>` when
  the raise site knows it, and `provider_not_ready` adds
  `X-CAO-Start-Init-Timeout-Follows-Setting: true|false`: `true` when that provider's readiness
  wait is `provider_init_timeout` (or a profile's override of it; a wait of
  `max(floor, provider_init_timeout)` only while the setting is at least the floor), `false`
  when it is a fixed number of seconds the setting does not change (a floor above the setting
  included). With `true`, `X-CAO-Start-Init-Timeout-Seconds: <n>` is the value that wait read,
  and `X-CAO-Start-Init-Timeout-Setting: server|profile` says where it came from: CAO's
  `provider_init_timeout`, or the started profile's own. `cursor_cli`, `kiro_cli` and `omp`
  read only CAO's, so they say `server` whatever the profile sets. A CLI that exited back to the
  shell during startup (Codex, OpenCode) or whose own config refused it (Codex) is
  `provider_failed`. The headers carry only these declared values, never exception text. A keyed replay's `424` (a create whose first try
  failed to initialize) says the first try's reason; the `424` of
  `POST /sessions/{session_name}/terminals` (and `:operator`) says it too. Other statuses send
  none of these headers. New codes can be added: a client treats one it does not know as
  `unknown`, and a response with no `X-CAO-Start-Reason` as `unknown`. Releases after CAO 2.8.0
  send them; 2.8.0 and earlier do not. The headers are not in the CORS `expose_headers` list,
  so a browser on another origin cannot read them; the web UI does not use them.
- `POST /sessions`, `POST /sessions/{session_name}/terminals` and
  `POST /sessions/{session_name}/terminals:operator` accept an optional `engine` query
  parameter, and `POST /terminals/run-step` an optional `engine` body field: the Kiro
  engine, `v2` or `v3` (`kas` is accepted as an alias of `v3`). It is valid only with
  the `kiro_cli` provider, and must agree with the profile's `engine`, if the profile
  sets one. Omitted, the profile's engine applies, else `v2`. An ephemeral Kiro helper
  runs on v3 only: an explicit `v2` is refused with `kiro_ephemeral_engine:v2`; omit
  the engine, or use `v3` (`kas`). See [Kiro v3 (preview)](kiro-cli.md#kiro-v3-preview).
- `GET /terminals/{terminal_id}/output?mode=full` (default) returns the
  StatusMonitor rolling buffer (most recent `state_buffer_max` bytes of streamed
  output — server setting, 32KB by default, see [Configuration](configuration.md)),
  not unbounded scrollback. Long sessions are truncated to the tail; use the
  on-disk terminal log for complete history.
- `GET /terminals/{terminal_id}/output?mode=screen` returns the backend's
  rendered current screen as plain text (no ANSI escapes), with trailing blank
  lines stripped. It reads directly from the backend's visible viewport, never
  from the StatusMonitor buffer — it is what the terminal is showing right now,
  not a history. On tmux this is `capture-pane -S 0` (the visible pane, no
  scrollback); on herdr CLI it is an approximation (the 50 most recent rendered
  lines); on herdr app it is `terminal.read` with `lines=0` (screen only, plain
  text). On the herdr backends a screen that could not be read answers 500
  rather than an empty `output`. On tmux, a window whose active pane is not
  its first (a person split it and selected the new pane) answers 500 too: the
  screen read would not be of the pane `/input` types into. Takes the same read, write or admin scope as `mode=full`. Clients that
  need to show the user what the terminal is displaying (e.g. the CAO Shelf
  "Needs you" card) can use this mode.
- `GET /terminals/{terminal_id}/answer-options` lists the quick replies CAO can
  send for the prompt a terminal is waiting on. It takes a read, write or admin
  scope. Unless the terminal's status is `waiting_user_answer` it returns
  `{"answers": []}`. Otherwise it returns `answers`, a `prompt_digest` (a hash of
  the provider, the terminal's output generation and the last lines of its
  output) and a `server_run_id` (new on every server start). `answers` is `["o"]`
  for a Hermes once-approval prompt, `["y", "n"]` for Codex's approval modal
  (plus `"p"` when the modal offers "don't ask again"), and `[]` for every other
  provider and prompt, including Hermes numbered prompts and Claude Code menus.
  An unknown terminal is a `404`; a malformed id is a `422`.
- `POST /terminals/{terminal_id}/answer` answers that prompt. It takes a write or
  admin scope, the same as `POST /terminals/{terminal_id}/input`. The JSON body
  holds exactly one of `answer` (a string, not blank, at most 4000 characters) or
  `key` (`Enter`, `Escape`, `Up` or `Down`), plus `status_generation` (the
  terminal's `status_generation` from `GET /terminals/{terminal_id}`),
  `prompt_digest` and `server_run_id` (both from `answer-options`). A request
  without `prompt_digest` or `server_run_id` is refused with `409`. A `key` is
  sent as a special key whatever the provider. An `answer` is accepted only for
  `hermes` and `codex` terminals, and only when it is one of the offered
  `answers`; Codex receives it as a key (`y` as `y`, `p` as `p`, `n` as
  `Escape`) and Hermes as pasted text. A `200` returns
  `{"success": true, "terminal_id": ..., "message": ...}`, with the message
  `Prompt key delivered.` or `Prompt answer delivered.`.
  - `400`: both or neither of `answer` and `key`, a blank or over-long `answer`,
    or a `key` outside the four.
  - `404`: no such terminal.
  - `409`: the terminal is not in `waiting_user_answer`; `status_generation` is not
    the terminal's current one, the digest or `server_run_id` does not match
    (a changed prompt or a server restart: `The visible prompt has changed`); the
    prompt was already answered (`This prompt has already been answered`); or
    input to the terminal is blocked.
  - `422`: FastAPI's validation error for a malformed id or a body without
    `status_generation`; or `detail.kind` is `unsupported_prompt_answer` (the
    provider is not `hermes` or `codex`, or the `answer` is not an offered one) or
    `hermes_numbered_answer_unavailable` (digits `1` to `4` at a Hermes numbered
    prompt, with a `message`; use the arrow keys and Enter, or the live terminal).
  - `500`: the key or text could not be sent; fetch `answer-options` again
    before retrying.
  - A prompt can be answered once. A delivered (or possibly delivered) `answer`,
    `Enter` or `Escape` spends its `status_generation`, so a repeat is a `409`;
    `Up` and `Down` do not. Fetch `answer-options` again after any `409` before
    retrying.
- Terminal creation accepts `use_worktree` (bool, default `false`, issue #100
  Phase 1): provisions an isolated `git worktree` on its own branch instead of
  sharing `working_directory` as given, requiring the resolved directory to be
  inside a git repository. At deletion, the worktree's working-tree contents
  are always discarded, but the branch is only deleted if it has no unmerged
  commits — commit and merge/push results before the terminal is deleted if
  they need to be kept. See the MCP `handoff`/`assign` tool descriptions for
  the full behavior.
- `working_directory` on `POST /sessions`,
  `POST /sessions/{session_name}/terminals` and
  `POST /sessions/{session_name}/terminals:operator` is normalized at the
  boundary the way an operator types it into a browser field: surrounding
  quotes (Explorer's "Copy as path") are stripped, `~` is expanded, and on WSL
  a Windows drive path (`C:\x\y` or `C:/x/y`) is translated to the interop
  mount (`/mnt/c/x/y`) when that drive is mounted. The normalization itself
  touches nothing on disk. The result is checked against the same path policy
  as the MCP tools (a missing target is judged by its nearest existing
  ancestor, so `/tmp/new` and `/etc/new` are refused). A relative
  path, an existing non-directory, an unmounted drive, a Windows path that
  walks out of its drive, a folder name over the 255-byte limit, or a
  directory the OS refuses to create is a `400` with a plain-language
  `detail` instead of a `500` from tmux. See
  [Working directory](working-directory.md).
- `create_working_directory` (default `false`) on those same three routes opts
  the request in to CREATING a missing `working_directory`. Default off, so the
  directory must exist -- which is the contract the MCP `handoff`/`assign` tool
  descriptions state, and they send nothing. The dashboard sends `true`
  whenever the operator typed a path. When a request does opt in, the directory
  is created only once the session or terminal is actually being created, after
  the duplicate-session, session-not-found, terminal-cap and delegation-ceiling
  checks, so a request rejected at any point leaves nothing behind.
- `GET /sessions/{session_name}`, `DELETE /sessions/{session_name}` and
  `POST /sessions/{session_name}/label` prefix-normalize their name the same
  way `POST /sessions` does, so `demo` and `cao-demo` address one session on
  every route.
- Session details include `pending_inbox_count` and `oldest_pending_inbox_at`
  on each terminal. The timestamp is UTC. It is `null` for an empty queue, a missing
  creation time, or an unparseable minimum timestamp. Clients can accept omitted keys
  from older servers. The summary uses the session route's existing read scopes.
- `POST /sessions/{session_name}/label` with `{"label": "..."}` sets a
  friendly display name for a session (trimmed; longer than 60 characters is
  a `422`, a control character or line break is a `400`; an empty string
  clears it). It is a pure display alias stored in
  `settings.json`, surfaced as `label` (or `null`) on `GET /sessions` and
  `GET /sessions/{session_name}`, and cleared when the session is deleted;
  nothing that references the real tmux session name is affected. Setting a
  label for a session that does not exist is a `404`; clearing is accepted
  regardless, since a session killed outside CAO leaves its label behind and
  this is the only way to remove it. Setting or clearing over a
  `settings.json` that exists but cannot be read is a `500` with nothing
  changed on disk; session deletion logs that same condition and completes.
- `POST /sessions` accepts optional `group`/`metadata` at creation, opting a
  session's initial terminal into peer discovery (a mid-session worker uses
  `PATCH /terminals/{terminal_id}/group`/`metadata` instead — see below).
  `group` is an ordered, general-to-specific array (e.g.
  `["tenant_1", "project_5"]`); `metadata` is a free-form JSON object the
  running agent updates via the `update_metadata` MCP tool. Both PATCH
  endpoints are whole-value replace, not merge, last-write-wins under
  concurrent calls, and reject an omitted field with `422` (an explicit
  `null`/`[]`/`{}` clears the value; omitting it does not).
- `GET /terminals/{terminal_id}/siblings` lists other terminals sharing a
  leading prefix of `terminal_id`'s own `group`, optionally narrowed by
  `depth`; a caller can never see a wider scope than its own group, and a
  terminal with no `group` set finds no siblings. Session-scoped by default
  — results are also filtered to the caller's own tmux session unless the
  explicit `cross_session=true` opt-in is passed. Sibling `metadata` is
  agent-authored, untrusted content — same trust domain as an inbound
  `send_message` body. The `list_siblings`/`update_metadata` MCP tools also
  require the `discovery` entry in `allowedTools` — a separate opt-in from
  orchestration tools, not bundled into `@cao-mcp-server` — see
  [Tool Restrictions](tool-restrictions.md) and
  [Discovery Tool Coexistence](discovery-tool-coexistence.md).

**`group` is an organizational label, not a security boundary.** On a
default install with auth disabled, a worker already has local shell access
to this API, so `group`/`discovery`/session-scoping provide no tenant
isolation or access-control guarantee even used together — do not build a
security boundary on top of them.

Terminal identifiers used in these routes are eight-character hexadecimal
strings. See [Control Planes](control-planes.md) for operator-facing choices.

#### Terminal lineage

`GET /terminals/{terminal_id}/lineage` returns who started an agent and whom
it started. It reads the `spawn_edges` lineage that every launch records (see
[Data Foundation P0](design/data-foundation-p0.md)). Read scope, like
`GET /journal`. Content-free: ids, labels and times only.

| Query | Default | Meaning |
|---|---|---|
| `up` | `true` | Include the launch that started this one, its parent, and so on. |
| `down` | `true` | Include the launches this one started, their children, and so on. |
| `depth` | `10` | Levels to walk in each direction, from `1` to `25`. Anything else is a `422`. |

The root is the launch that the terminal's record names (its `launch_uid`),
also when that launch has ended: an older open launch of the same terminal id
is not used instead. When there is no terminal record, or it has no
`launch_uid`, the root is the terminal id's newest open launch, or its newest
launch when none is open. So an agent that has ended still shows its team. A
terminal id with no launch record is a `404`.

The response is `{"root", "nodes", "truncated"}`. `root` is the root node's
`id`. `nodes` is a flat list, ordered by `level` and then by launch. Siblings
are never included. Every node has the same keys, and a key that does not
apply to its kind is `null`:

- `id` and `parent_id`. `parent_id` names a node in the same response, or is
  `null`.
- `level`: `0` at the root, `1` for its children and `-1` for its parent.
- `kind`, one of:
  - `launch`: one launch, with `launch_id`, `launch_uid`, `terminal_id`, `run_id`,
    `primitive`, `parent_source`, `root_reason`, `session_name`,
    `target_name`, `provider`, `started_at`, `start_confirmed_at`, `ended_at`,
    `end_reason`, `alive` and `has_edge`. `primitive` says how the launch was started, one
    of the values in [section 4.3 of the design](design/data-foundation-p0.md#43-primitive).
    `root_reason` says why a launch with no parent is a root (`operator`,
    `scheduled_flow`, `remote_inbound` or `unknown`), and is `null` for a
    launch that has a parent. `launch_uid` is the launch's random UUID, or `null`
    for a launch recorded before the field existed.
  - `run`: the workflow run that a step hangs under when no terminal started
    it, with `run_id`.
  - `unresolved`: a parent terminal that the child's edge names without a
    launch, with `terminal_id` and `reason` `unknown`. The parent had no open
    launch when the child was created. Its terminal id can have other launches,
    so the route on that id may still return a team. The walk up stops there.

A launch is recorded before its agent CLI starts, so one that is still starting
is in the result with `alive` `true`. One that failed to start stays in the
result with `end_reason` `launch_failed`. `start_confirmed_at` is when CAO saw
the agent ready. A launch that has a `launch_uid`, but no `start_confirmed_at`
and no `ended_at`, is still starting, or the server stopped or the create
request was cancelled while it was starting. CAO does not know then whether the
agent came up.

A launch with no edge of its own has `has_edge` `false`. Its edge was pruned
after `data_foundation.spawn_edges.retention_days`, it was recorded before
`spawn_edges` existed, or its edge insert failed (the launch is still
recorded). It is still a `launch` node with the same `id` from every starting
point, but its own parent is not known, so the walk up stops at it. Retention
keeps an ended launch's edge while a kept edge names it as the parent, so a
walk down still reaches a live descendant of an ended launch.

Nodes are keyed on the launch, never on the terminal id, because a later agent
can reuse a terminal id. A child is matched on its parent's launch. `alive` is
`true` only for a launch that has not ended, whose terminal row exists, and
that is the newest open launch of its terminal id. The terminal id of an ended
node may belong to a newer agent now.

`truncated` is `true` when `depth`, or the cap of 1000 nodes, left out a node
that exists. A client that acts on a whole branch should refuse a truncated
result rather than act on part of it. In-process callers use
`lineage_service.walk_lineage`, which returns the same JSON.

`truncated` `false` does not prove that a branch is whole, for two reasons.
Retention still removes an ended launch's edge once it is past
`data_foundation.spawn_edges.retention_days` and no kept edge names it as the
parent, so old ended launches drop out of a walk down. It keeps every edge
between a live launch and its root, so a live descendant is still reached.
And a walk down finds a launch only through that launch's own edge, so it
cannot reach a launch with no edge, or anything below it: one recorded before
`spawn_edges` existed, one whose edge insert failed, or one whose edge was
pruned before this rule shipped.

The walk reads one level at a time, so it is not one snapshot. A launch that
starts or ends during the call may or may not be in the result. A client that
acts on a whole branch should walk again after it acts, to catch a launch that
started in the meantime.

#### Terminal descriptions

Terminal responses include a persistent `description: string | null`, independent
of `metadata` and `group`. The optional JSON `description` field is accepted by
`POST /sessions`, `POST /sessions/{session_name}/terminals`, and
`POST /terminals/run-step`. Creation replaces line separators (including CRLF,
NEL, and Unicode line/paragraph separators) with spaces, removes remaining C0/C1
controls (`U+0000–001F`, `U+007F–009F`, including interior tabs), trims outer
whitespace, and truncates to 64 Unicode code points. This counts neither bytes
nor visible grapheme clusters. An empty normalized value is stored as `null`.

For the first terminal of `POST /sessions`, omitting `description` uses the
supplied session name as its default description. Explicit `{"description": null}`
suppresses that default. Clients generating random session names should send
`null`; other creation routes have no session-name default.

`PATCH /terminals/{terminal_id}/description` replaces the value and returns the
updated terminal. With authentication enabled it requires `cao:write` or
`cao:admin`. Its JSON body must include `description`: an omitted key returns
`422`, while `null`, an empty string, or whitespace alone clears the value.
Editing applies the same normalization, but **rejects** a normalized value over
64 code points with `422` instead of truncating it. A valid body for a missing
terminal returns `404`; invalid bodies may return `422` before existence is
checked.

Reusing a terminal does not update its description. Idempotent creation retries
also preserve an operator's subsequent edit. A non-null normalized creation
description participates in the request fingerprint: omitting it is not
equivalent to supplying a nonempty description on a retry. Normalization applies
to new inputs and edits; existing rows and stored fingerprints are not migrated.

#### Worker memory briefing fields

- `memory_pack: object | null` (default `null`) is accepted on all three bodies.
  Only local terminal creation and run-step support a pack; `POST /sessions`
  returns `400` ("memory_pack is only supported on local assign and handoff").
  Packs require `memory.enabled` and `memory.briefing.enabled` and a local
  memory owner. The pack accepts only:
  `keys` (up to 10 nonempty strings of at most 256 characters each, without
  control characters, `<`, `>`, `\`, or `/`; normalized to at most 60
  characters), `query` (string of at most 200 characters), and `access`
  (`"read_write"` only; default `"read_write"`). Keys and query default to
  empty. Non-object values (such as lists or strings) fail request-body parsing
  with `422`; invalid objects return `400` with the validation detail:
  "memory accepts only keys, query and access",
  "memory.keys must be a list of at most 10 nonempty keys",
  "memory.keys must contain valid keys",
  "memory.query must be at most 200 characters", or
  "memory.access only supports read_write; read_only is not yet available".
  The remaining `400` details are "worker memory briefing requires
  memory.enabled", "worker memory briefing requires memory.briefing.enabled",
  "worker memory briefing requires a local memory owner", and, for run-step
  reuse, "memory_pack cannot be combined with reuse_terminal_id".
- `memory_briefing: object` is present on the returned `Terminal` and
  `RunStepResponse` when an explicit pack was supplied and resolved. It has
  `briefed` key/scope pairs (at most eight), `dropped` key/reason pairs, and
  `digest` (a hash of note identities and versions, not note bodies).
  Without an explicit pack the response omits `memory_briefing`.
- A failed `POST /terminals/run-step` that ran on a known worker names it in a structured
  detail `{message, kind, terminal_id}`: a crashed worker, a provider error or a
  declared file that fails its check is 502 (`kind` `error`, `provider_error` or
  `produces_failed`), a step that ran long is 504 (`timeout`), and a step whose
  answer could not be read from the worker is 500 with `kind: "extraction_failed"`. A bad
  terminal reference is 404, and any other unclassified failure (the catch-all) is 500 with a
  plain-string detail, no `kind` and no worker. Clients read `terminal_id` from the field.
  `assign` and `handoff` never take a terminal id from the text of a 5xx, so a plain-string
  5xx (the catch-all 500, or a proxy in front of a remote node) names no worker and no remote
  terminal is deleted for it. They accept a 5xx's `terminal_id` field only when it is a
  well-formed terminal id.
- `RunStepResponse` from `POST /terminals/run-step` optionally includes
  `memory_written`, an array of content-free worker write events, when receipt
  tracking is enabled and the local receipt read succeeds. An empty array
  means no writes in this step. On a remote memory owner, a failed watermark
  read, or a failed receipt read, it instead includes
  `memory_receipt_error: "memory_receipt_unavailable"`; with tracking off,
  both fields are omitted. Events carry `key`, `scope`, and `op`, plus `undo`
  for a superseded note when available; the array is capped at 50 entries
  with a `truncated` marker if more exist.

#### Delegation body fields

Three JSON bodies carry delegation-decision fields for the decision points
(see [Launch decisions](decisions.md#points-and-states)): `CreateTerminalBody`
(`POST /sessions/{session_name}/terminals`), `CreateSessionBody` (`POST /sessions`),
and `RunStepRequest` (`POST /terminals/run-step`).

- `delegation_message: string | null` (default `null`) is accepted by all three
  bodies. If supplied, an empty string returns `422`; otherwise it must be a
  nonempty string or omitted entirely. On `CreateTerminalBody`/`CreateSessionBody`
  it is the only source the delegation decision reads — the decision runs only
  when it is present. On `RunStepRequest` it substitutes for `prompt` as the
  decision's input when supplied, and falls back to `prompt` when it is not.
- `delegation_kind: "handoff" | null` (default `null`) is accepted by
  `CreateTerminalBody` and `CreateSessionBody` only. Only the literal `"handoff"`
  is accepted; any other value returns `422`. Setting it requires
  `delegation_message` to also be set and `initial_message` to be absent, or the
  request returns `422` ("delegation_kind requires delegation_message and no
  initial_message"). Setting `delegation_message` without `delegation_kind`
  instead requires `initial_message` to be set with
  `initial_message_orchestration_type` equal to `"assign"`, or the request
  returns `422` ("delegation_message requires delegation_kind or an ASSIGN
  initial_message").
- `orchestration_type: "handoff" | null` (default `null`) is `RunStepRequest`'s
  equivalent of `delegation_kind` — this body has no `delegation_kind` field.
  `orchestration_type` and `delegation_message` must be supplied together or
  both omitted, or the request returns `422` ("orchestration_type and
  delegation_message must travel together"). That check runs first, so
  supplying only one of the two fields alongside `reuse_terminal_id` returns
  the "must travel together" `422`, not the one below. Both fields combined
  with `reuse_terminal_id` return `422` ("delegation fields cannot be combined
  with reuse_terminal_id").

#### Files a step has to write

`produces: string[] | null` (default `null`) is accepted by `RunStepRequest`
(`POST /terminals/run-step`) only: 1 to 16 paths, relative to the step's working
directory. The files are read before the terminal is created and again after the
answer. Then the step fails with `502` and `kind: "produces_failed"` unless each file is
a regular file of at most 64 MiB in that directory, is not empty, and is new or has
changed content. The message quotes the end of the answer, if one was found. A refused
path, an unknown or refused working directory, or a file that cannot be read before the
step gives the same error with `terminal_id: null`, and no agent starts. An empty list,
more than 16 paths, or `produces` with `use_worktree` or `reuse_terminal_id` returns
`422`. See
[Declaring the files a step writes](workflow-scripts-authoring-guide.md#declaring-the-files-a-step-writes).

### Durable handoff results

- `POST /terminals/run-step` runs one agent step and accepts an optional
  `job_id` (32-character lowercase hex, e.g. `uuid4().hex`, generated by the
  caller). Supplying it opts the call into durable persistence; omitting it
  behaves exactly as before, with no persistence overhead.
- A step-level `detail.kind` distinguishes worker failures (`error` -> 502),
  in-band provider refusals (`provider_error` -> 502), declared files that
  fail their check (`produces_failed` -> 502), and timeouts (`timeout` ->
  504); callers branch on `kind`, not the numeric status alone. A reused Kiro
  terminal (`reuse_terminal_id`) whose identity check is still running, or whose
  screen hides the row that names the agent, answers `identity_pending` -> 409
  with `retryable: true`: nothing was typed, so retry the same call once it is
  ready. One that now runs another agent, for example plan mode, answers
  `agent_changed` -> 409 with `retryable: false`: nothing was typed, and a person
  has to switch the agent back first. See
  [Kiro CLI](kiro-cli.md#troubleshooting), item 7.
- `GET /handoff-results/{job_id}` retrieves the persisted record for that
  `job_id`. `state` is one of `running` (step still in progress), `completed`
  (result in `last_message`), or `error` (failure in `error_message`). `404`
  means the `job_id` is unknown — never sent, or already purged by the
  retention sweep (`RETENTION_DAYS`, same window as terminals and inbox
  messages).
  A completed local handoff may carry the same optional `memory_written` or
  `memory_receipt_error` fields as `RunStepResponse`, including after a timed-out
  request; an unavailable receipt does not erase the persisted result.
- Use it when a `handoff` returned `pending=true` with a `job_id`: the MCP
  transport closed before the result arrived, but the step's outcome was
  written server-side before the worker terminal was torn down. Agents call
  the `get_handoff_result` MCP tool rather than this route directly.
- Scope-gated like other content-serving GETs (`read`, `write`, or `admin`):
  `last_message` carries raw worker output. Enforced only when an IdP is
  configured; a no-op on a default install with auth disabled. Treat `job_id`
  as a capability — it is the sole retrieval credential for that output.

### Inbox

- `/terminals/{terminal_id}/inbox/messages` sends and reads terminal inbox
  messages. A read accepts `after_id`: it returns only messages with a higher
  id, and `order=asc` then sorts by id, so the last id is a safe cursor. Each
  row has `is_system_notice`, true for a notice that CAO wrote itself.
- `POST /terminals/{terminal_id}/inbox/messages/read` marks messages
  that are pending for this terminal as read, so they are never typed; requires `cao:write` or
  `cao:admin`. The body is `{"ids": [...]}`, 1 to 100 message ids. It returns
  `{"marked": [...], "working": true}`. `working` is false when the terminal was
  not `processing`; then nothing was marked. Ids that are not pending, or not
  this terminal's, are ignored. An unknown terminal returns `404`. Mark only
  messages the agent has read: see
  [Reading and Marking Messages](inbox-delivery.md#reading-and-marking-messages).

Agents normally use the in-session
[supervisor protocols](../skills/cao-supervisor-protocols/SKILL.md) rather
than calling these routes directly.

### Workflows

- `/workflows*` creates, updates, deletes, validates and inspects workflow specifications.
- `POST /workflows` creates a spec (`201`); requires `cao:write` or `cao:admin`. The body is
  `{name, source, tier}`. `tier` is `"python"` (the default) or `"yaml"`, and the server picks
  the file extension from it: `<name>.py` or `<name>.yaml`. The name must be bare, with no
  path and no extension. Invalid specs or refused paths return `400`, existing names or tier
  collisions `409`, and storage failures `500`.
  - A YAML create validates the source with the YAML grammar check before writing. It returns
    `{name, path, content_hash, findings, status, reserved_notes}`, where `findings` is empty,
    `status` is `pass` or `pass_reserved`, and `content_hash` is the sha256 of the bytes written.
  - A YAML create returns `400` when the YAML does not parse or fails the grammar check (the
    detail lists every error), when the spec's `name:` differs from the route name, or when the
    source is over 256 KiB. It returns `409` when a workflow with that name exists in either
    tier, as `<name>.yaml`, `<name>.yml` or `<name>.py`.
- `PUT /workflows/{name}` replaces a spec (`200`) using a required `expected_hash`;
  requires `cao:write` or `cao:admin`. It takes the same optional `tier`, defaulting to
  `"python"`. Unknown names return `404`, stale hashes or tier collisions `409`, invalid specs
  or refused paths `400`, and storage failures `500`.
  - A YAML update replaces the YAML file at its own path (`<name>.yaml` or `<name>.yml`) and
    returns the same body as a YAML create. It also returns `409` when the workflow is a Python
    workflow, and when both `<name>.yaml` and `<name>.yml` exist.
- `GET /workflows/{name}` returns the parsed spec. For a YAML spec the body also carries `path`,
  `source` (the file text) and `content_hash` (the sha256 of the file bytes). That hash is the
  `expected_hash` a YAML `PUT` compares. Each YAML step carries `call` and `params`, which are
  `null` when the file does not set them. A YAML body also carries `format_version`, the format
  the file is written in, and `needs_upgrade`. For a format 1 file the parsed spec is its
  upgraded form, so it reads as format 2. A Python spec's body is unchanged.
- `DELETE /workflows/{name}` deletes a spec and its index row (`200`); requires `cao:admin`.
  An unknown or already-deleted name returns `404`; invalid paths return `400`.
- `GET /workflows/{name}/upgrade` previews a YAML workflow's upgrade to the current spec
  format (`200`); requires `cao:read`, `cao:write` or `cao:admin`. The body carries
  `from_version`, `to_version`, `needs_upgrade`, the `source` and the `upgraded_source`, the
  `removed_keys` the upgrade drops (keys format 1 ignored, a step's `when` included),
  whether the file `has_comments` (comments are not kept), and the `content_hash` the
  `POST` compares. A `.py` file with the same stem returns `409`.
- `POST /workflows/{name}/upgrade` writes that upgrade (`200`) with a body of `{expected_hash}`;
  requires `cao:write` or `cao:admin`. It recomputes the upgrade from the file on disk, so a
  file changed since the preview is refused with `409`. It writes to the file the preview
  read, which keeps its name even when that differs from the workflow's `name:`.
  - A `409` from either upgrade route has `detail: {message, kind}`. `kind` is
    `stale_hash` when the file changed since the preview, so reading the upgrade again fixes
    it. It is `tier_collision` when a `.py` file has the same stem, and `write_conflict` when
    the file is not directly in the workflows folder. Reading the upgrade again fixes neither.
  - A run started from an older file is refused with `409` and an upgrade message; resume is
    not refused.
- `POST /workflows/validate` accepts exactly one of `path` or `source` (`200`);
  requires `cao:read`, `cao:write` or `cao:admin`. The `source` form validates a draft
  without writing a file. Its optional `tier` picks the check: `"python"` (the default) lints
  the source as a script, and `"yaml"` returns the YAML result
  `{status, reserved_notes, errors, format_version, removed_keys}`. `status` is `pass`,
  `pass_reserved`, `fail` or `upgrade_required`. `upgrade_required` means a format 1 file whose
  upgraded form validates; `removed_keys` lists what its upgrade would drop, and
  `format_version` is the format the file is written in. A script result (`tier:
  "script"`, from the `"python"` source form or a `.py` path) has `format_version: null`, as
  its `GET /workflows` row does. Validation or size failures are reported in the `200`
  result. Supplying both forms or neither, sending `tier` with `path`, or sending source that
  cannot be encoded as UTF-8 returns `400`.
  - For a YAML spec, in either form, once the grammar check passes, each step's params are
    checked against the params its profile declares. Each error is added to `errors` and makes
    `status` `fail`. A profile that is not installed or fails to load adds no error. See
    [Params a profile declares](workflows.md#params-a-profile-declares).

The spec-route scope checks apply when authentication is enabled.

- `POST /workflows/runs` starts a run **inline** and holds the connection until it
  finishes, returning the complete result. Its optional `working_directory` field selects
  the script run's project root; it is ignored for YAML workflows. `caller_id` (also on
  `:submit`, `resume` and step replay) names the terminal starting the run; every agent
  step is then bounded by that terminal's recorded delegation ceiling. It is persisted on
  the run's journal row, so a resume re-binds to the original caller. A script-tier
  `POST /terminals/run-step` whose run has no live record (server restarted) is
  refused with 403. When authentication is enabled, the script sends the run token
  the server gave it (`CAO_WORKFLOW_RUN_TOKEN`) as its bearer. That token is valid
  on this route only and for its own run and generation only: a request that names
  another run is refused with 403, and a token that is no longer valid (the script
  exited, the run was cancelled or resumed, or the server restarted) with 401. Under
  a run token the body cannot change the caller either: a `caller_id` other than the
  run's own starter, a `caller_ceiling` on a run that has a starter, and the handoff
  fields (`orchestration_type`, `delegation_message`, `claim_id`, `job_id`) are
  refused with 403. See
  [Servers with API authentication](workflow-scripts-authoring-guide.md#servers-with-api-authentication).
- `POST /workflows/runs:submit` starts a run **asynchronously**: it returns `202` with
  `{run_id, state, links}` as soon as the run is durably journaled, then drives the run in
  the background. The `links` map always carries `self`/`status`/`result`/`cancel`;
  `events` appears only on a build that serves the events route, so treat it as optional.
- Both run routes refuse a YAML workflow that uses a reserved mode, a step whose `call` is
  `assign` or `send_message`, or a step that sets a loop field (`until`, `max_iterations`,
  `on_stall`, `on_no_progress`), with `501`. The refusal comes before the run is journaled,
  so no run row exists for it. A step's `when` is not reserved: see
  [YAML step field: `when`](workflows.md#yaml-step-field-when).
- Both run routes refuse a YAML workflow with `422` when a step's params do not fit the
  params its profile declares. `detail` is a string holding every error, joined by `; `. The
  refusal comes before the run is journaled. Resume and step replay use the journaled spec and
  do not check again.
- `GET /workflows/runs` lists journaled runs newest-first (`?state=`, `?limit=`).
- `GET /workflows/runs/{run_id}` **inspects** a run: run metadata, current state, and
  each step's durable projection — including the step's full `output_json` and
  `error` text. ⚠️ This is the most payload-bearing read on the surface, and the
  output it returns is **not** gated by `workflow_journal_capture_output`; see the
  retention note in [Configuration](configuration.md#memory-memory). It is a
  superset of the older status-snapshot shape, so callers reading only
  `state`/`current_step_id`/`steps[].{id,state,attempts}` are unaffected.
  - `steps[].terminal_id` is set as soon as the step's terminal exists, while the step
    runs. Before the run view it was set only after the step ended, and never for YAML
    runs.
  - `steps[].result` is the step's final answer, or `null`:
    `{"text": "...", "status": "completed", "truncated": false, "redacted": false}`.
    It is parsed from the step's saved result envelope. `text` is the step's last terminal
    message with secrets redacted (`redacted`) and capped at 32 KiB (`truncated`). A step
    that failed or was cancelled has empty `text`, and its state as `status`. `result` is
    `null` for a step that has not settled, for runs from before the run view, and for an
    envelope that does not parse.

  The terminal journal write is made up to three times (two retries). No retry
  starts once one second has passed since the first attempt. An attempt on a locked
  journal waits out the 5 s busy timeout, so such a write is tried once; failures that
  return quickly get the retries. The limit keeps `cao workflow cancel` on a script run,
  which waits for this write, from spending three busy waits on it. Script and YAML runs
  that finish on their own share the limit. They publish the terminal state only after
  the write returns, so the terminal state is reported after one busy wait instead of three, but the row stays non-terminal even if a
  later attempt might have succeeded. If every attempt fails, the server logs
  `terminal journal write failed for run '<run_id>'`
  at ERROR, and this route reports the run's in-memory terminal `state` and
  `current_step_id`, so `cao workflow wait` and MCP `workflow_wait` end. The journal
  row stays non-terminal, and nothing repairs it yet (reconciling it is tracked in
  [#1663](https://github.com/awslabs/cli-agent-orchestrator/issues/1663)). To
  recover such a run:

  1. Check the run. `cao workflow status <run_id>` shows the terminal state.
     `cao workflow result <run_id>`, `GET /workflows/runs` and the result that MCP
     `workflow_wait` returns still show the row's non-terminal state, and
     `cao workflow events` keeps following the run. Ctrl-C stops `cao workflow wait`
     or `cao workflow events` without cancelling the run, and so does
     `--timeout <seconds>` on `cao workflow wait`.
  2. Note the terminal state now. It is held only in memory: after a restart the
     status route reads the row again and reports the run as running.
  3. Cancel and delete are refused until a restart: `cao workflow cancel` answers
     `409` because the in-memory run is terminal, and `DELETE
     /workflows/runs/{run_id}` answers `409` because the row is not.
  4. Fix what made the write fail (the logged error names it), then restart
     cao-server. Until step 5, the status route reports the run as running, so
     `cao workflow wait` on it polls until you press Ctrl-C or its `--timeout`
     expires.
  5. Cancel the run. The row is marked `cancelled`, even for a run that had
     completed, and the status and result routes then agree.
     - Script run: `cao workflow cancel <run_id>` marks the row `cancelled` at any
       point after the restart.
     - YAML run: until #1663 lands, `cao workflow cancel <run_id>` marks the row
       `cancelled` only when it is the first request for the run after the
       restart. A status read first (`cao workflow status`, `cao workflow wait`,
       the web UI) loads the run back into memory with nothing driving it. Cancel
       then answers `200`, but the row stays `running`. If that happens, restart
       cao-server again and cancel the run before anything reads it.
       `cao workflow resume <run_id>` also accepts the row, but it runs again every
       step that is not journaled as completed.
- `GET /workflows/runs/{run_id}/steps/{step_id}/screen` returns a running step's screen:
  `{terminal_id, text, truncated, redacted, captured_at}`. `text` is plain text with no
  escape codes: the visible screen plus the scrollback above it, at most 200 lines and
  64 KiB, with secrets redacted. Rows the terminal wrapped at its width are joined first,
  so a secret that wraps is still redacted. herdr cannot join them, so on herdr a secret
  split across lines is not redacted. `captured_at` is an ISO-8601 UTC time. The capture is
  read-only: it attaches no client, sends no input and never resizes the agent's window.
  Malformed `run_id` or `step_id` 400; unknown run or step, or a step with no terminal
  recorded, 404; a terminal that has ended 410 (read the transcript instead).
- `GET /workflows/runs/{run_id}/steps/{step_id}/transcript` returns a finished step's saved
  transcript: `{terminal_id, text, truncated, redacted}`. `text` is the last 256 KiB of the
  terminal's `<terminal_id>.scrollback` file, starting at a line, with secrets redacted.
  CAO saves that file with wrapped rows joined, for the same reason as the screen.
  Secrets are redacted before the text is cut, so a secret split at the cut is never
  returned in part. `truncated` means the file holds more than `text`. Malformed `run_id`
  or `step_id` 400; unknown run or step, no terminal recorded, or no transcript file yet
  (the step is still running, the run predates the run view, or the file was deleted after
  `RETENTION_DAYS`) 404.
- Both step routes take the terminal id from the step's journal row, never from the
  request.
- `GET /workflows/runs/{run_id}/result` returns the complete retained result. It is
  assembled from the journal, so it answers for a **detached, in-flight, or post-restart**
  run — not only a finished one. No run-level `output` field is returned (run-level output
  is not journaled); per-step outputs are on `steps[].output`.
- `GET /workflows/runs/{run_id}/artifacts` lists the run's string inputs that name a report
  file the web UI can show: `{run_id, artifacts: [{input, path, available, size}]}`.
  `GET /workflows/runs/{run_id}/artifacts/{input_name}` returns that file as
  `{run_id, input, path, size, content}`. The caller names an **input**, never a path:
  the recorded value must resolve (symlinks followed) to a regular `.md` file directly in
  the system temp dir and be at most 256 KiB. Unknown run 404; undeclared or non-string
  input 400; a path outside that directory or not `.md` 403; no such file 404; too large
  413 (refused, never truncated).
- `POST /workflows/runs/{run_id}/cancel` cooperatively cancels a run;
  `POST /workflows/runs/{run_id}/resume` re-drives a crashed/failed one, or one that waits at a
  gate. Resume answers `501`
  when the run's journaled spec sets a loop field, which a run journaled before that refusal
  existed can do.
  Cancel answers `409` once the run has ended, even while the server is still cleaning up
  after it (`… is already finishing; cannot cancel`). For a script run, the first of these
  decides its final state: the cancel, the script's exit, a failed start or its time limit.
  A cancel that arrives after the script process has exited gets `409`, even while the run
  still reads as running. A run that waits at a gate (`awaiting_approval`) can be cancelled.
- `POST /workflows/runs/{run_id}/steps/{step_id}:replay` re-executes **one** recorded step
  live, resolving its prompt from that run's journal (spec snapshot, resolved inputs,
  predecessor outputs). Optional body `{prompt_override}` replaces the prompt *template*
  (its `{{...}}` references still resolve against the run). Write-scoped, because it runs
  an agent — but read-only with respect to the run: no journal row is written and no event
  is emitted, so a step can be re-probed repeatedly, concurrently, and on a run that is
  still going. That also means replays are invisible to a journal-as-audit-log reader (they
  are logged at INFO instead). YAML tier only (script tier -> 400). A step that FAILS is a
  `200` whose body carries `error`/`error_kind`; unknown run or unknown step -> 404,
  unusable spec snapshot -> 422, unresolvable or empty prompt -> 400. The `200` covers
  terminal-layer failures too, not only step timeouts: a provider that never initializes
  and a completed step whose output cannot be extracted are both reported as data, since
  neither says the request was bad. The 4xx/422 list is exactly the preflight checks —
  every one of them is decided before the step runs. Approval-relevant profile or memory
  drift returns `409` with `detail.kind: "plan_inputs_changed"` before the step launches.
- `GET /workflows/runs/{run_id}/events` returns the run's ordered event timeline with
  any **declared** gaps. One content-negotiated path, two arms: send
  `Accept: text/event-stream` (or `?stream=true`) for a live SSE follow, otherwise a
  JSON page. `?after_seq=` is the replay cursor and must be `>= 0`; on the SSE arm it
  takes precedence over `Last-Event-ID`. A gap is data the server declares when an
  append was lost — never inferred by the client from seq numbering.
  - `terminal.created` is emitted as soon as a step's terminal exists, before the step
    finishes. Each attempt that opens a terminal emits one, carrying `step_id`, `attempt`,
    `terminal_id`, `provider` and `agent_profile`. Per attempt the order is
    `step.attempt.started`, `terminal.created`, then the attempt's outcome
    (`step.completed`, `step.attempt.failed`, `step.failed` or `step.skipped`). The
    structured-output reprompt runs on a new terminal within the same attempt and emits
    its own `terminal.created`, with the same `attempt`, after `step.reprompted`.
  - `step.skipped` carries a `reason`: `upstream_halt` (an earlier step halted the run),
    `cancelled` (the run was cancelled), `condition_false` (the step's `when` did not
    hold), `upstream_skipped` (the step's prompt uses the answer of a skipped step) or
    `not_on_path` (no step that ran sent the run to it). A step skipped by its condition,
    by `upstream_skipped` or by `not_on_path` never started, so it has no attempt events.
    A decision step skipped by `upstream_skipped` still decides its `next`. Validation
    gives such a step an `else`, and a case that reads a skipped step is false. If a case
    reads a step that has no validated answer, the step then also emits `step.failed`
    with `error_kind` `condition`. A step whose `when` cannot be decided, because the
    step it reads has no validated answer, emits `step.failed` with `error_kind`
    `condition` and `attempt` 0.
- `GET /workflows/runs/{run_id}/compare?against={other_run_id}` reports per-step
  differences between two runs. Outputs are compared at the reference level, never by
  diffing payloads. An unknown id on **either** side is a 404, not a partial compare.
- `GET /workflows/runs/{run_id}/diagnostics` returns a troubleshooting bundle: spec
  identifier + content hash, sanitized inputs, the event timeline with declared gaps,
  step outcomes, provider/agent/engine environment, and terminal/artifact references.
  Output excerpts appear only when `workflow_journal_capture_output` is on;
  `capture_enabled` in the body declares which posture produced the bundle.
- `DELETE /workflows/runs/{run_id}` removes a run and all its retained data (run row,
  steps, events, gates, seq high-water) in one cascade. Requires a write or admin scope.
  A **running** run returns 409 — cancel it first; an already-absent run returns 204.
- `GET /terminals/{id}/output/range?start=&length=` reads a byte-exact window of a
  terminal's append-only log, for correlating a step with the terminal output it
  produced. `length` is capped server-side.

All seven reads above (inspect, the step screen and transcript, events, compare,
diagnostics, and the run list) require a `cao:read`, `cao:write`, or `cao:admin` scope
**when authentication is enabled**. With no IdP and no `CAO_AUTH_LOCAL_TOKEN` configured,
which is the default, that check is inert.

See [Workflows](workflows.md).

### Fleet

Read-only views of a CAO cluster's workers, reached through the fleet's worker broker
(`CAO_ELASTIC_BROKER_URL` / `CAO_ELASTIC_BROKER_TOKEN` in cao-server's environment). No
broker configured, unreachable, or erroring is a `503` carrying the broker's message.
Releasing workers and shutting the fleet down stay CLI actions (`cao worker release`,
`cao fleet shutdown`). This is the Kubernetes worker fleet behind `cao fleet`, not the
sessions-and-terminals fleet in the AG-UI stream.

- `GET /fleet/status` mirrors `cao fleet status`: `{broker, live, cleanup_pending, states}`.
- `GET /fleet/workers` mirrors `cao worker list` (`?all=true` for `--all`):
  `{broker, workers: [{worker_id, state, reason, agent_profile, provider, age_seconds,
  workload_present, cleanup_pending, lease_tracked}]}`. Only those fields are returned.
- `GET /fleet/workers/{worker_id}` mirrors `cao worker status`:
  `{worker_id, lease, terminal, terminal_error, last_output}`. `terminal` carries
  `{id, name, session_name, agent_profile, provider, status}`; `last_output` is capped at
  4000 characters. A malformed id is `400`; no lease and no answering worker is `404`.

### Memory and graph

- `/settings/memory` reports memory enablement (including `learning_enabled`).
- `/memory*` lists, reads, exports, and deletes memories.
- `/memory/relationships*` lists, creates, patches, promotes, rejects, and
  soft-deletes typed relationships between memories. `GET` is read-scoped and
  capped by `limit` (default 50, max 100); the mutating routes are write-scoped.
  `DELETE` is a soft-delete — the row is retained with `status=deleted`.
- `/graph/{provider}*` projects and exports graph views.
- `/outcomes` records (`POST`, write-scope) and lists (`GET`) workflow
  outcomes for the self-learning loop. Both return 404 while
  `memory.learning_enabled` is false, and **503 when `settings.json` exists but
  cannot be read** — learning fails closed, so an unreadable file resolves to
  "disabled" internally, and reporting that as 404 would tell the caller a
  configuration story about a filesystem fault. These are the routes the
  `report_outcome` / `list_outcomes` MCP tools call.
  `POST /outcomes` also takes an optional `launch_terminal_id` (the MCP
  tool's `terminal_id`), which links the outcome to that terminal's launch
  record. The link is checked against the stored record before anything is
  written: only a self-report (`source_terminal_id` equals
  `launch_terminal_id`) or the launch's direct creator (the record's
  `caller_id`) may link. The route answers **403** and writes nothing when
  records exist for that id and none is bound to the reporter, or when
  `launch_terminal_id` comes without a `source_terminal_id`. When
  `launch_terminal_id` is sent, the response carries `launch_linked`: `true`
  if the outcome was joined to a launch record, and `false` if it was written
  without a link (no record for the id, a self-report on a launch that has
  already ended, or a link that could not be read or written).
- `/internal/memory/*` serves the memory tools on a node that does not own the
  database (`CAO_MEMORY_API_URL`). Its `key` is validated leniently and then
  normalised, matching what the tools have always done in-process — the strict
  operator rule would reject keys that work without the gateway.

See [Memory](memory.md), [Self-Learning](self-learning.md), and
[Knowledge Graph Viewing](knowledge-graph-viewing.md).

### Flows

- `/flows*` creates, validates, lists, reads, edits, deletes, enables, disables, and runs
  scheduled flows. `GET` routes require `cao:read`, `cao:write`, or `cao:admin`; the routes
  that change a flow require `cao:write` or `cao:admin`; `DELETE /flows/{name}` requires
  `cao:admin`.
- `POST /flows/validate` checks a flow definition and writes nothing (`200`); requires
  `cao:read`, `cao:write`, or `cao:admin`. The body is `{name, schedule, agent_profile,
  provider, prompt_template}`, and `provider` defaults to `kiro_cli`. A value that `POST /flows`
  would refuse while parsing the body, such as a name with `/` or a `prompt_template` that is
  missing, `null`, or not a string, comes back from this route as a field error. A `schedule`
  longer than 256 characters, or one that does not fire within 41 years
  (`this schedule never fires`), is a field error too. The result is `{valid, errors, next_runs}`:
  `errors` lists `{field, message}` entries,
  and `next_runs` holds the next three fire times in the server's local time zone (empty when
  the schedule has an error). The route takes no `script` field and checks no path.
- `POST /flows` creates a flow (`201`); requires `cao:write` or `cao:admin`. The body is
  `{name, schedule, agent_profile, provider, prompt_template, enabled}`. `enabled` is optional
  and defaults to `true`; `false` registers the flow without arming it. The server writes
  `<name>.flow.md` under `CAO_HOME_DIR/flows` only after the definition passes validation.
  - `422` with `{"detail": [{loc, msg, type}]}` when the body fails parsing, including a name
    that contains `/`, `\`, or `..`, a control character in `schedule`, `agent_profile`, or
    `provider`, and an empty `agent_profile` or `provider`.
  - `422` with `{"detail": {"errors": [{field, message}]}}` when the definition fails
    validation. Nothing is written.
  - `409` when the name is registered, or when the new file is the file another flow is
    registered from. The existing file and row are unchanged. The server reports a
    definition error before a name conflict.
  - `422` with a message string in `detail` for any other `ValueError` while registering the
    file, and `500` for a storage failure.
- `PUT /flows/{name}` edits a flow in place (`200`) and returns it; requires `cao:write` or
  `cao:admin`. The body takes `schedule`, `agent_profile`, `provider`, and `prompt_template`,
  each optional. Any other field, including `script`, returns `422`. The server validates the
  merged definition, rewrites the flow file through a temporary file and a rename, and updates
  the row. Other front-matter keys, such as `script` and `engine`, are kept, and comments in
  the front matter are not. An enabled flow gets a new `next_run`; a disabled flow stays
  disabled.
  - `404` for an unknown name.
  - `422` with `{"detail": {"errors": [{field, message}]}}` for an invalid merged definition.
    Nothing is written.
  - `409` when the flow's file is not under `CAO_HOME_DIR/flows`, or no longer exists. The
    server does not touch the file.
- `DELETE /flows/{name}` removes the registration and leaves the flow file in place.
- `POST /flows/{name}/enable`, `POST /flows/{name}/disable`, and `POST /flows/{name}/run` change
  or run a registered flow; `run` returns `{executed}`.

See [Flows](flows.md), including
[the changes for existing callers](flows.md#changes-for-existing-callers).

## PTY WebSocket

Connect to:

```text
/terminals/{terminal_id}/ws
```

The path must identify an existing terminal. An accepted connection grants
full read/write access to that terminal's PTY, including command input.

### Authentication

Authentication is enabled when `CAO_AUTH_JWKS_URI` or `AUTH0_DOMAIN` is set
(IdP mode), or when `CAO_AUTH_LOCAL_TOKEN` is set on its own (local-token
mode). In IdP mode the handshake requires a valid bearer token granting
`cao:write` **or** `cao:admin`, matching `POST /terminals/{terminal_id}/input`.
These are existing CAO scopes; `cao:read` alone does not permit interactive
PTY access. In local-token mode the bearer must equal `CAO_AUTH_LOCAL_TOKEN`
exactly; a match carries the full scope set.

Send the token in the `Authorization` bearer header, or in the `token` query
parameter for clients that cannot set that header. An extracted header token
takes precedence over the query parameter. Passing the Origin check does not
supply a bearer token; the client must provide it. Keep token-bearing URLs out
of logs and use TLS for remote connections.

With none of the authentication-enabling variables set, no token is required
and any caller that reaches the port has full PTY access.
The client-IP and Origin restrictions still apply in every mode. See the
[authentication configuration](configuration.md#auth-auth--env-var-only).

### Client access boundary

By default, only loopback clients identified as `127.0.0.1`, `::1`, or
`localhost` are allowed. `CAO_WS_ALLOWED_CLIENTS` adds comma-separated client
IP addresses or hostnames to that allowlist. A literal `*` disables the
client-IP restriction. A handshake whose peer address cannot be determined is refused unless `*` is
set: an unattributable peer fails closed, it does not skip the check. The
pinned uvicorn never leaves the peer unset (its proxy-headers middleware
rewrites it to a host/port pair even for empty or malformed forwarded values),
so this guards against other ASGI servers or middleware, not a default deployment.

Adding clients or using `*` widens who can reach the PTY handshake; it does
not bypass authentication when enabled. With authentication disabled,
clients that also pass the Origin check receive full PTY read/write access.
Treat either allowlist change as a security-boundary change and do not expose
the endpoint to untrusted networks. See the
[network configuration](configuration.md#network-network--env-var-only) for
related server settings.

### Frames and messages

The server sends binary WebSocket frames containing raw PTY bytes.

Clients send JSON in text frames:

```json
{"type":"input","data":"ls -la\n"}
```

The `input` message writes the UTF-8 string in `data` to the PTY.

```json
{"type":"resize","rows":24,"cols":80}
```

The `resize` message changes the PTY dimensions. Missing values default to 24
rows and 80 columns.

### Close outcomes

Client-IP, Origin, and authentication refusals happen before the WebSocket
upgrade. They reject the HTTP handshake with `403`, rather than delivering a
WebSocket close frame. The handler uses these server-side refusal codes:

- `4003`: the client is outside the allowed client-IP set.
- `4403`: the browser Origin is not allowed.
- `4401`: authentication is enabled and the token is missing, invalid, or
  grants neither `cao:write` nor `cao:admin`.
- `4409`: the Kiro terminal's deferred initialization failed and CAO reclaimed
  its untrusted runtime.

After the connection is accepted:

- `4003`: terminal/backend target metadata is invalid.
- `4004`: the terminal does not exist, or the backend cannot attach to it.
- A normal viewer disconnect detaches that viewer and preserves the session.

Malformed JSON, missing input data, unsupported message types, and other
forwarding errors do not currently have a documented stable application close
code.
