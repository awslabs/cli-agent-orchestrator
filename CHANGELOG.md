# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

- **Writers check the schema version** (#775). Direct database writes from the CLI,
  gateway, memory service, journal and ORM are guarded. After a newer CAO upgrades
  the schema, guarded writers and ORM connections in older CAO processes refuse,
  including read-only memory commands and MCP recall; read-only `cao decisions status`
  still reports. Restart those processes with the installed CAO.
  Older `cao-server` processes answer HTTP 503 with restart or retry advice on
  polled session, terminal and workflow routes when the schema is refused.
- **Database diagnostics and backups** (#775): add read-only `cao db status
  [--json]` and dry-run-by-default `cao db backups` with explicit,
  migration-locked `--keep N --apply` retention.

- **`cao-runner` stops cleanly on SIGTERM and SIGINT** (#745). It removes its ready file at
  once, takes no new call, closes the hub connection with code 1001 (at most 5 s) and exits 0,
  so a runner pod stopped by a rollout ends `Succeeded` instead of `Failed`. It exits within
  15 s even if something hangs, also while its event loop is blocked; a second signal exits
  at once. Other exits stay non-zero: 2 for a configuration refused at startup (now also a
  malformed hub URL such as `ws://[bad`, which used to crash with 1), and 1 for a refused
  handshake or a crash; a hub answering the upgrade with `401` (a wrong runner token) or
  `403` now exits 1 instead of being retried forever, while other statuses, refused
  connections and timeouts are still retried. Nothing changes on the server: a
  cleanly stopped runner's terminals read `unknown` and its pending calls fail as
  outcome-unknown, as for a lost connection; agent work is not drained or moved. The example's
  runners need no `preStop` hook (see `base/runners.yaml`).
- **Remote runners on EKS in Nitro Sandboxes, and on Graviton [EXPERIMENTAL]** (#745). In
  `examples/deploy/remote-runners/`, `overlays/eks/deploy.sh` gains these
  options and changes:
  - **Upgrade note for plain EKS:** a re-run lowers the runner's memory ceiling from 3Gi to
    2Gi. 2Gi clears every workload measured: an agent at work peaked near 1.5 GiB. Heavier
    work, such as large compiles or several test workers at once, can pass 2 GiB and would
    now be OOM-killed. If yours may, set `CAO_RUNNER_MEMORY=3Gi` before running the new
    `deploy.sh`.
  - **Sandbox option:** `CAO_EKS_SANDBOX=1` applies the new `overlays/eks-sandbox`. Each runner
    pod runs in its own Nitro Sandbox (`runtimeClassName: isolated-sandbox`). Its requests are
    sized for the sandbox VM: 2 vCPUs and 2Gi, with limits equal. The pod template carries
    `sandbox.amazonaws.com/` limits for network, DNS and conntrack, and raises the overlay
    disk to 1G and 3000 IOPS. Runners spread across nodes instead of requiring one per node.
    `cao-server` stays an ordinary pod. In a sandbox the runner makes the EFS mount itself, so
    the overlay lets runners reach the stack's two mount targets on TCP 2049. The addresses
    come from the new `WorkspaceMountTargetIpA` and `WorkspaceMountTargetIpB` stack outputs.
    `deploy.sh` refuses the sandbox on a cluster older than Kubernetes 1.36, or with an
    `aws-efs-csi-driver` add-on older than 3.5.0. The stack's default `KubernetesVersion` is
    now 1.37. An existing stack keeps its version; the README gives the upgrade steps.
  - **`CAO_ARCH`:** `amd64` or `arm64` sets the image platform and the node selector of both
    workloads. The default is arm64 in a sandbox and amd64 otherwise, so enabling the sandbox
    also moves `cao-server` to arm64 unless `CAO_ARCH=amd64` is set. arm64 adds a `cao-arm64`
    Auto Mode node pool of Graviton families.
  - **Image tag:** the default tag now ends with the architecture. It differs from earlier
    tags, so the first run after upgrading builds a new image. With `CAO_EKS_SANDBOX=1`, a set
    `CAO_IMAGE_TAG` is refused unless `CAO_ARCH` is set too. Images pushed before the suffix
    are amd64, and a pinned tag's platform is not checked. Plain EKS takes a pinned tag as
    before. The image is now looked up, built and pushed before `deploy.sh` changes anything
    in the cluster. A failed image step leaves the cluster as it was.
  - **Docker endpoint:** `DOCKER_HOST=ssh://...` builds on a remote daemon. Without it,
    `deploy.sh` reads the endpoint of the selected `docker context`: `DOCKER_CONTEXT`, or the
    current one. The build, the registry login and the push all use that endpoint. Before,
    the login and push went to the default daemon. A `tcp://` context is refused. The context
    is read with `docker context inspect`, which Docker CLI 19.03 and later have, not
    `docker context show`, which needs 23.0. docker is used only when an image is built, so a
    re-run whose image is already pushed needs none.
  - **Runner memory:** without the new variables, the EKS overlay applies the same manifests
    as before apart from the image tag and the runner's memory. The runner now requests 1Gi
    with a 2Gi limit (was 768Mi and 3Gi), sized from agent runs measured on a live cluster.
    `CAO_RUNNER_MEMORY` sets that limit, at least 1Gi; `3Gi` restores the old one. In a
    sandbox it sets the request and the limit.

- **Schema migration safety (#775):** startup records and verifies the 2.5
  baseline, refuses unknown or newer schema versions, serializes upgrades and
  snapshots an existing database before applying a pending upgrade. See
  `docs/updating.md` for backup and recovery instructions.

- **Breaking: execution runtimes from the first #745 slice (#834) are removed, before any
  release shipped them.** `3.0-beta1` replaces them with the remote terminal backend, where
  `cao-server` keeps providers, status detection and the inbox and execution-only runners drive
  tmux. Removed: the `cao-bridge` console script, `WS /runtime/channel`, `GET /runtimes`,
  `POST /runtimes/{runtime_id}/terminals`, the `CAO_RUNTIME_TOKEN`, `CAO_RUNTIME_TOKEN_FILE`,
  `CAO_RUNTIME_LAUNCH_TIMEOUT`, `CAO_BRIDGE_*` and `CAO_LOCAL_EXECUTION` settings,
  `CAO_NODE_MODE=bridge` in the EKS image's entrypoint, and the
  `examples/cao-clusters/kubernetes/remote-runtime/` example. There is no migration path: stop
  any `cao-bridge` runtimes and their terminals before upgrading. A database written by the
  beta keeps its nullable `terminals.runtime_id` column; nothing reads it any more.
  The EKS image keeps the Wolfi base, and still checks the kiro-cli archive's published
  sha256 before running its installer. Its entrypoint now refuses `CAO_NODE_MODE=bridge`
  instead of starting `cao-server` in its place.

- **Remote terminal backend [EXPERIMENTAL]** (#745). With `terminal.backend = "remote"`
  (`CAO_TERMINAL_BACKEND=remote` or `cao-server --terminal remote`), one `cao-server` keeps the
  API, the database, orchestration, status detection and the inbox, and places every terminal
  on an execution-only `cao-runner` (new console script) that drives tmux on its own host or
  pod. A runner dials out to the server's runner hub (its own port, `9891`) with a shared token
  (`CAO_RUNNER_TOKEN_FILE` or `CAO_RUNNER_TOKEN`); the terminal row records its runner
  (`terminals.runner_id`, nullable, added idempotently), and `GET /runners` lists the runners.
  Routes that reach a remote terminal answer `503` (runner not connected, or no room), `504`
  (outcome unknown) or `502` (the runner reported a failure); a terminal whose runner is out
  of reach or whose output stream has a gap reads `unknown` until a fresh snapshot is
  processed, including after a server or runner restart. A runner's report is accepted only
  from the terminal's owner or the runner its pending placement chose. A runner refuses
  `ws://` to anything but loopback unless `CAO_RUNNER_ALLOW_INSECURE=1`; the hub can serve
  `wss://` (`CAO_RUNNER_TLS_CERT` / `CAO_RUNNER_TLS_KEY`). Under this backend `cao-server`
  refuses to start with API authentication configured, refuses Python workflow scripts and
  flow pre-scripts (`409`), and launches only `claude_code` and `mock_cli`, whose launch
  does no execution-host work on the server (`terminal.remote_providers` can only narrow that
  list).
  Docs: `docs/remote-runners.md`; example:
  `examples/deploy/remote-runners/` (a cluster-neutral base, a kind
  overlay, and an EKS Auto Mode overlay with its CloudFormation stack: EFS workspace, gp3
  server state, `wss://` between runners and the hub, and Bedrock for the runners through
  EKS Pod Identity).

## [2.8.0] - 2026-12-28

### Added

- Add persistent memory note kinds, exclude state notes from startup context and refuse vault migration of state notes, optionally pin listed ruling notes, and provide `cao memory store`; unreadable settings or invalid `note_rulings` now refuse memory writes and forgets (#1335). (#1640)
- `cao profile preview` shows a worker's tool grants, delegation ceiling and workflow step arguments without launching the worker. (#1878)
- Hand ready backlog work to a Claude Code conductor when it ends a turn, behind `backlog.wake.mode: "on"`: the new `cao-stop-hook` program, run as a Stop hook, asks the server for work the bound conductor may start and keeps the turn going with it, within the per-episode, spacing and interval limits. The hook always lets the conductor stop when there is no work or no server, and `cao backlog status` shows whether it runs. (#2016)
- Add the flows-and-schedule entry to the agent feature map. (#2029)
- The Hermes CAO Shelf page gains the history drawer, All history, Settings, tier toggles, the terminal status line, stale dimming, a live region and the NEEDS YOU count, with the `GET /history` and history rows routes. (#2036)
- Add `cao workplace init NAME` to set CAO up to work through a list (the backlog), and `cao launch --workplace NAME` to start its conductor. With `cao-server`, these three commands are the whole setup. Setup shows its plan and asks before it changes a setting. For a Claude Code conductor, a second question lets CAO hand it ready work by itself. (#2051)
- Send an idle conductor a message when backlog work is ready, behind `backlog.wake.message: true` in `backlog.wake.mode: "on"`. At most one message waits per conductor launch, also when it is bound to several workplaces, except in two rare cases that `docs/backlog.md` describes. It is taken back when it is out of date or the Stop hook hands over work, and `cao backlog needs-you` says when messages don't arrive. `cao backlog wakes --withdraw` takes a waiting message back by hand. (#2052)
- Add `cao act check`, which measures a push or a pull request before anything is sent: an estimate of files and lines, outgoing commits, secret patterns that these commits add, and changes in `.github`. With `--online` it makes one read of GitHub, for the state of the branches. It says what it could not measure or scan, changes nothing, and is off until you set `act.enabled` to `true`. (#2071)
- With the event journal on, each `needs_you_record` row that opens or closes also adds a `needs_you.opened` or `needs_you.closed` event in the same transaction. The events hold metadata only. (#2076)
- `GET /needs-you` can also list what waits for a person in the backlog, as the kinds `backlog_item` and `backlog_workplace` with only `kind`, `id` and `waiting_since`. It is off by default: set `backlog.wake.needs_you_feed` to `true` while wakes are active. Clients of the list must skip a kind they don't know. (#2080)
- `step()` and `run_step()` in workflow scripts, and HTTP `POST /terminals/run-step`, accept `produces`, a list of files that the step writes. When a file is missing, empty, unchanged since the step started, or unreadable, the step fails with HTTP 502 and `kind="produces_failed"`. The error quotes up to 512 characters from the end of the answer. With some providers, such as Cursor CLI, a step without a found answer fails with `extraction_failed` before the files are checked. `produces` was ignored before, so scripts that already pass it are now checked too. An older server still ignores it, so restart `cao-server` after updating. Completed steps that an older server saved without checking stop with `diverged` when you resume. Delete or restore the previous files, then rerun with `cao workflow resume <run-id> --decide <step_id>=rerun`. (#2083)
- Add a worktree example that shows how `assign` with `use_worktree=true` isolates parallel workers. (#2089)

### Changed

- The `cao-workflow` skill now searches for installed workers and checks their permissions before requesting approval. (#1878)
- Messages that queued up while an agent was busy now arrive in one turn instead of one turn each, every message unchanged under its own label. This works for Claude Code and for Kiro CLI on its v2 engine, on tmux versions before 3.7. A question that someone waits on still has a turn of its own. `GET /needs-you` lists a terminal whose inbox messages may not have arrived, as `unconfirmed_messages` (#1904). (#2053)
- CI runs on every pull request, whatever its base branch, and on pushes to `3.*` branches as well as `main`. (#2079)
- `cao act check` now ends in a decision: allow, ask or refuse. You write the rules in one file for each workplace, and `cao act rules` shows them. They count only while the file has the exact bytes that you last confirmed with `cao act rules confirm` in a terminal. A secret, a missing fact or a change in `.github` is never allowed by a rule. Text that only looks like a secret, such as `token = ...` in code, asks and lists every place. It is an advisory preview: nothing is sent. (#2102)
- Explain when to use each CAO memory note kind and recognize kind lines with surrounding whitespace. (#2106)

### Fixed

- `memory_get`, `memory_related`, `memory_forget` and worker briefings act on a vault note whose key contains a double hyphen instead of missing it or using another note. Relationship lists and the memory graph show the links of such a note, and it no longer stops `cao memory vault reconcile`. `cao memory vault migrate` skips a native file whose name is not its stored key, so `--delete-source` cannot delete another note. (#1979)
- A script-tier run started in a subdirectory of a Git repository now records the untracked files of the whole repository, not only those below the subdirectory, and with `diff.relative=true` also the tracked changes. If the repository has untracked files, below the subdirectory or elsewhere, or such tracked changes, the plan needs a new approval. Untracked files outside the subdirectory now count towards the 64 MiB limit, so such a run can be refused with `untracked_too_large`. (#1983)
- Memory repair no longer fails with Too many open files when a memory store has more notes than the open-file limit; repair errors and logs now include errno, and topics deleted while repair runs are left out of the report and no longer fail the run (#1996). (#1998)
- An inbox message that waited 10 minutes or longer before CAO typed it now starts with a note that says when it was sent, such as `[Late message: sent 2026-03-04 05:06 UTC, 3 h 12 min ago] The tests pass now.`, so an agent can tell old news from new. Messages delivered sooner, and messages that start with `/`, `!` or `@`, are typed as before (#1904). (#2005)
- Replace only the documented `${VAR}` placeholders in agent profiles. `$VAR` and `$$` in a prompt stay as written, so naming a managed variable no longer puts its value into the prompt. A profile that used `$VAR` as a placeholder needs `${VAR}` now. (#2011)
- `handoff` and `assign` (also when tasks are enabled) no longer freeze the agent's other MCP tool calls while they wait: their HTTP calls now run off the MCP server's event loop, so a long handoff no longer blocks status checks or messages from the same agent. `handoff`, which can wait for the worker for many minutes, runs on the same small `cao-mcp-long` thread pool as `workflow_run` and `workflow_resume` so it does not hold the threads the other tools use. (#2019)
- The live output of a working terminal no longer shows its old text again after an ordinary input or during a silent command, on new terminals and on those that survived a `cao-server` restart. It can still happen, as before, with progress bars, apps that repaint in place, a resize right after an input, and some very long outputs. (#2025)
- Some waits on a worker never started, so the agent that waited heard nothing when the worker stopped, and it counted as waiting for good. This happened when the task or a follow-up was typed, had failed, or its worker was deleted before the wait opened, and when a worker was created without a first task. Such waits now start or end as they should, and the first start after the upgrade puts right those that are already stuck (#1977). (#2027)
- The EKS example now gives Claude Code workers 120 seconds, not 30, to start `cao-mcp-server`, by forwarding `MCP_TIMEOUT` from the broker. A broker that uses the default passthrough list needs `MCP_TIMEOUT` set, so update `broker.yaml` together with the broker image. (#2038)
- Recognize the `/mcp` completion hint in Kiro CLI 3.14.0 during v3 startup checks. (#2041)
- Codex launches without an agent profile now apply the per-launch `effort` override. (#2043)
- BM25 and hybrid project-scoped memory recall now include recorded `cwd_hash` alias directories. (#2044)
- Retry one unanswered screen read during Claude Code startup on herdr-app when the startup prompt handler has at least 20 seconds left for the terminal lookup and screen read. (#2049)
- If `cao-server` stopped before it delivered a new worker's first task, the agent that repeats the create with the same `idempotency_key` is now told so even if it has sent the worker a message in between. Before, the create only answered with success. It is still not told if the worker has already answered (#2015). (#2050)
- `cao workflow run --input` no longer turns digit-only or `true`/`false` text into a number or bool for `string` inputs, so values like `1234` or `02139` reach the workflow unchanged. The server now converts the text for `int` and `bool` inputs, so restart `cao-server` after upgrading the CLI (#2060). Thanks @Apocalypse10110. (#2062)
- `cao skills add <folder> --force` no longer deletes the installed skill when the folder is that skill itself, or when the copy fails. (#2065)
- The rendered screen no longer draws terminal string controls such as Claude Code's tmux-wrapped desktop notification, so an AG-UI Approve on a Claude Code permission dialog is no longer refused ("the cursor is not on a 'Yes' option") a few seconds after the dialog appears. (#2072) (#2073)
- Claude Code launches without an agent profile now apply the per-launch `model` and `effort` overrides. (#2081)
- Codex MCP server config overrides now ignore `null` `args` and `env_vars` values instead of failing with `TypeError`. (#2082)
- When you rerun a workflow script step, structured output (`workflow_return`) that an earlier attempt already returned is no longer saved as the rerun result. On Python 3.14, the file check of task records (`artifact_present@1`) no longer treats a file as missing when its folder denies access or its name is too long. It treats the file as unreadable, as on 3.11 through 3.13, so the result is `unknown`, not `fail`. (#2083)
- Resume a comprehension gate with the decisions already reported for that part, let the user revisit gaps after triage, and skip triage when the review has no findings. (#2084)
- Cancelling a script workflow run just as its script exits, crashes, reaches its time limit or fails to start no longer leaves its result, status and saved record disagreeing. Whichever comes first decides how the run ends: a cancel that comes first ends it as `cancelled`, and a cancel that comes too late gets `409` (`already finishing`). A cancel right after a successful exit used to discard the output and end the run as `cancelled`; now the run ends as `completed`. (#2090)
- OpenCode 1.x answers keep their line breaks and tabs. Before, code, lists and steps came back to the supervisor as one long line. (#2092)
- MCP Apps views now send `appInfo` in the `ui/initialize` handshake, as the MCP Apps SDK schema requires, instead of `clientInfo`. A host that validates the handshake, such as the Claude and Cursor panes of MCPJam 3.31.0, no longer rejects it with a `-32603` error, so the view is no longer left hidden there. (#2095)
- `cao config set agents.roles.<name>` now keeps the other custom roles when `settings.json` stores them under `agents.roles`; before, it deleted them or replaced them with an old flat copy. (#2104)
- `cao env get`, `cao env list` and agent profiles now use a managed `.env` value exactly as it was stored; before, a `${VAR}` inside the value was replaced or removed. A hand-written `.env` value that refers to another variable is no longer expanded. (#2105)

## [2.7.0] - 2026-12-25

### Added

- Add ephemeral agent declarations to script workflow steps with replay-safe identities and an operator-controlled tool ceiling; non-empty ephemeral or model_tiers settings require re-approval for new runs, while existing runs retain frozen manifests and empty blocks preserve plan identity. (#1080)
- Add opt-in `timeout_excludes_waiting` and `max_waiting` to run-step, pausing the completion timeout while the agent awaits a user answer under an optional cumulative cap (HTTP 504 `kind="timeout"` when reached, HTTP 422 without the flag), and return `waited_seconds` on live and replayed step results; the `cao_workflow` client widens its socket budget to match (#1249). (#1337)
- Add consent-gated `cao remote connect` with pinned host keys and managed SSH configuration; it stops before writing when an existing SSH entry resolves to a different user, and restores its config and pin changes after a failed SSH probe, failed key installation, or declined installation. It skips prompts that would change nothing, turns off X11 forwarding for managed hosts, and with `--rekey` always asks in a terminal before replacing a pinned host key, even with `--yes`. (#1414)
- Memory recall adds opt-in snippet detail with a matched-term excerpt and `memory_get` hint, optional v2 fields (`fact_date`, `edited_at`, `match`, `status`, `earlier_entries`), and exact `memory_get` reads with bounded last-written-first history, truncation flags and links. (#1445)
- Add an agent-runnable setup guide index, template and shared snippets, with front matter for the existing guides. (#1517)
- Add a keyless mock_cli orchestration E2E CI job covering API handoff, assigned worker replies, bidirectional inbox delivery, and the headless runner with real tmux. The mock CLI cannot invoke tools, so this job does not exercise MCP tool calls. (#1522)
- Opt-in same-key memory supersede reports provide version-pinned undo through the `memory_restore` MCP tool and internal restore route. (#1527)
- Add a phone-friendly agent screen with recent output, prompt replies, and shareable hash routes for tabs and agents. Hermes numbered prompts use phone arrow keys and Enter; one-tap number answers are not included. Add `POST /terminals/<id>/answer` (terminal write scope) and `GET /terminals/<id>/answer-options` (terminal read scope). Guard `POST /terminals/<id>/input` with opt-in `refuse_if_waiting`; desktop Home and Agents quick-send also refuse with a message while an agent waits for an answer. (#1571)
- Export spans and metrics over OTLP/HTTP (`http/protobuf`) when `OTEL_EXPORTER_OTLP_PROTOCOL` or a per-signal protocol variable asks for it; other values such as `http/json` are refused. (#1581)
- **YAML workflows can branch** (#1372). `when:` runs a step only when one comparison on an earlier step's answer holds: `==`, `!=`, `contains` or `!contains`, or `>`, `>=`, `<` or `<=` on an `integer` field. A `next` list of `when`/`to` cases with an optional `else` makes a step a decision. A list with no `else` must cover every value of one field, and needs an `else` when a step it reads can be skipped. A skipped step carries the reason `condition_false`, `upstream_skipped` or `not_on_path`, and the run page says why. The workflow builder writes each step's `output_schema`, `when` and `next`. The Workflows page lists every stored workflow with search, filters and its last run, and shows its flow as a diagram with What if and Run history. (#1597)
- Add a phone app shell with bottom navigation, an agent Inbox list and persistent screen routes. (#1618)
- Add opt-in, scope-filtered entity mentions and an entity map for memory notes. (#1623)
- Add opt-in Claude Code memory imports with `cao memory import PATH --format claude_code_auto_memory --scope global`. Unused imported notes stay out of first messages until explicitly recalled. `memory_store` now rejects the reserved `provider-import` tag on ordinary notes, and re-importing an OKF export strips the tag with a warning. (#1628)
- Add opt-in, task-ranked first-message memory injection with bounded rules, hooks and provider budgets. (#1629)
- Show an ephemeral marker in session status, the web UI and creation logs. (#1630)
- Add an informational risk-label script that classifies a PR's changed paths as high, medium or low risk. (#1633)
- Add opt-in worker memory briefing packs for local assign and handoff, with first-message hooks and content-free results. (#1643)
- Add agent-runnable guides for installing CAO and setting up the Claude Code, Codex and Kiro CLI providers, listed in the setup index as rehearsed. (#1647)
- Add an opt-in manual workplace backlog with durable requests, checked completion, and server refresh. Enable both `backlog.enabled` and `tasks.enabled` for the HTTP routes and operator CLI. (#1648)
- Add opt-in durable task records with versioned completion checks and advisory CLI acceptance. An `artifact_present@1` file that existed at the first assignment must change to pass, and `cao task accept` works only after the current worker's `reported_done`, counts for that report only (each new `reported_done` needs a new acceptance) and runs the check. CLI approve, hold and cancel bypass owner checks for any same-user process with `CAO_TERMINAL_ID` unset; history marks them advisory, and `who` comes from the OS account. (#1650)
- A scheduled workflow sets an informational `risk: low`, `risk: medium` or `risk: high` label on open pull requests about every 15 minutes. The label never blocks a merge, and a failed run opens or updates one tracking issue. (#1652)
- Record one `spawn_edges` lineage row per agent launch, and add the resolved parent to the `terminal.created` journal event as an optional, versioned `parent` object. `POST /sessions` accepts an optional, lineage-only `launched_from_terminal_id` (at most 64 characters), which `cao launch` and the ops MCP `launch_session` send. (#1654)
- Add a `vibe` provider for Mistral Vibe 3.2 (`cao launch --provider vibe`, or `provider: vibe` as in [`examples/basics/cross-provider/developer_vibe.md`](/examples/basics/cross-provider/developer_vibe.md)): CAO preserves `~/.vibe` (hooks included), delivers agent instructions, skill prompts and memory context in the Mistral Vibe start prompt, passes stdio MCP servers via a private overlay, reads OSC 7501 status reports (seeding from `logs/terminal/<id>.log` across `cao-server` restarts), extracts answers from the session journal, and applies prompt-only tool restrictions (see [`docs/vibe-cli.md`](/docs/vibe-cli.md)). (#1656)
- Add an opt-in role-family memory identity for local ephemeral helpers. (#1657)
- Record session, terminal, inbox and assignment metadata in a durable timeline, on by default (disable with `events.enabled=false`), readable through `GET /journal`. (#1658)
- `POST /terminals/{id}/reattach[?adopt=true]` re-attaches a surviving or hand-recreated tmux window's output pipeline on demand, without restarting `cao-server`. (#1664)
- Add opt-in, content-free worker memory write receipts with `memory.receipt.enabled` (default off): handoff results include `memory_written`, and assign replies include a receipt block. (#1671)
- Add an optional AWS CDK Python app for provisioning the remote EC2 box. (#1673)
- Add `cao memory dream --dry-run` with deterministic, reversible staging-only consolidation and fail-closed recall gating; live application is reserved for the memory workflow. (#1699)
- Opt-in `memory.store_scope_feedback.enabled` adds a scope-reach line to successful memory-store replies and suggests a two-call move to project scope for newly created global notes that look repository-specific. The memory tool and skill now explain how to choose a scope. (#1701)
- Add `scripts/check_setup_guides.py` to check agent-run setup guides for front matter, step checks, unsafe or unparseable command lines, unknown CAO commands, and broken links. (#1702)
- Installed CAO builds can list and read their own agent-led setup guides. (#1704)
- `cao profile list --json` prints profiles as JSON. (#1742)
- Add `GET /needs-you`, one read-only list of what is waiting for a person. It lists terminals that wait on a person. While workflow approval is required, it also lists script plans that were refused and not yet approved. The list is oldest first and has no limit. A terminal item carries a kind, an id and roughly when the wait began. A plan item also carries the workflow name and the time of the last refusal. A new `workflow_plan_request` table is written beside each approval refusal. It works on tmux, Herdr and Herdr app. (#1761)
- Accept Agent Plugins 1.1.0 packages next to 1.0.0: the schemas of both versions are pinned, and the rules are chosen by the declared `$schema`. In 1.1.0 a non-object `extensions` is fatal and a bad per-server `extensions` skips only that server; `displayName`, `privacyPolicyUrl` and `termsOfServiceUrl` are accepted; and a `hooks.json` loads with one informational finding and is never read. 1.0.0 packages load as before, with two changed findings: an unsupported `$schema` message now lists the supported versions, and a 1.0.0 `plugin.json` with a 1.1.0 `mcp.json` is reported as `mcp.schema_version_mismatch` instead of `mcp.schema_unsupported`. MCP is disabled in both cases, as before. (#1766)
- Add opt-in external backlog attempts behind `backlog.attempts.enabled`, with operator `observe_attempt` and `close_attempt` requests, attempt read routes, and the `cao backlog attempts` and `close-attempt` commands. (#1818)
- Optionally close idle child agents after `terminal.idle_timeout.idle_minutes` (off by default). (#1824)
- Add `cao conductor backlog` to bind the backlog's conductor by session name or terminal id, and a conductor-only `start` route that links a backlog attempt to a new task, both behind `backlog.attempts.enabled`. (#1828)
- Allow `cao config set memory.vault` to write the whole vault configuration object, validated with VaultConfig before persisting; `memory.vault.*` subkeys remain rejected. (#1829)
- Add the bundled read-only `cao-code-coach` comprehension gate skill, the `Optional Comprehension Gate` section in `cao-supervisor-protocols`, and the `docs/skills.md` refresh instructions for upgrading existing installs. (#1856)
- `cao memory import` of an OKF bundle now reports `created dates not carried: N` for topics whose `created` date is reset to their `timestamp`, and `history files not imported: N` for `history/` files it does not read. Each line appears only when N is above zero. The import itself is unchanged (#1859).
- Add the profiles-and-install entry to the agent feature map. (#1874)
- Add read-only `cao memory doctor --check` reports: notes that look like working state (a dry run), families of notes about the same thing (with a seeded labelling sample and a false-match rate from labels), notes the expiry sweep never reaches, recall cost and repeats from the audit log, and notes handed out vs returned vs opened. `--json` prints the full report. The checks never write to the memory home, the database, the audit log or an index. (#1877)
- Add `cao memory vault init` to configure an Obsidian vault from folder-to-scope mappings without hand-writing the `memory.vault` object. (#1885)
- Add a local `git_contains@1` backlog check that is done when a commit is on a local branch, `main` by default. It reads the repository with read-only git commands, never fetches, runs no repository code and spends at most about five seconds on git per refresh. (#1889)
- Workflow script lint now warns (`duplicate-step-id`) when two `step()`/`run_step()` calls pass the same string-literal `step_id=`, naming the line of the first use. (#1891)
- Add agent requests to the backlog behind `backlog.mcp.enabled`: the bound conductor and its workers file requests with `caller_id` under a server-enforced role table, the conductor's adds into an approved group inherit the approval, and four MCP tools (`backlog_list`, `backlog_get`, `backlog_request`, `backlog_start`). (#1895)
- Add a dry run of backlog wakes behind `backlog.wake.mode`: on each refresh CAO records which ready items it would wake the bound conductor about, under eight item gates, per-episode caps and spacing, with a preview, a wake ledger, status and `show` fields, `wake_sent`, `wake_item` and `wake_skipped` events, and `cao backlog wakes`. Nothing is delivered. (#1923)
- `memory.usage_receipt.enabled` (default off) records which notes agents open with `memory_get`, without note text; `cao memory doctor --check usage` reports the count, receipts are kept for 90 days, and forgetting a note removes its name from them. (#1925)
- Add late items and needs-you rows to the backlog wake dry run: a ready item that was woken `max_per_episode` times without a start, or has been ready for `backlog.wake.late_ready_hours`, is marked late in `show`, in lists and with a `late` event, and `cao backlog needs-you` lists what waits for a person with the command to run. The marks are simulated in a dry run, and nothing is delivered. (#1951)
- Add operator-filed GitHub facts, pull-request merge and CI checks, and a read-only workplace GitHub status route to the manual backlog. (#1955)
- `memory.usage_receipt.enabled` (default off) now also records what each `memory_recall` returned, including recalls that found nothing, without the query or any note text; `cao memory doctor --check recall` reports the number of recalls, their sizes, repeats and empty results. (#1971)
- Backlog holds can wait on GitHub pull requests and issues, and fix-CI items wait while checks run or failures are shared across the repository. (#1994)

### Changed

- Reject box names ending in `-dash`; restrict AWS profile names to 1–256 safe characters (letters, digits, `_`, `.`, `@`, `+`, `:`, `/`, and `-`, excluding leading `-`, `:` or `/` and `..`); rename the `cao remote check --json` SSH checks to `ssh-client` and `ssh-connect`. (#1414)
- The CAO window example for the Herdr app draws no mark for an idle or done agent, and only a talkable agent's unseen reply keeps its green dot. Its fold button folds the left sidebar to Herdr's rail (76 px on macOS, 44 px elsewhere) with a rail form for the Sessions and Agents blocks, and the agent's recap is no longer shown. (#1594)
- **BREAKING: YAML workflows have a format version, and every step names its `next`**. A YAML workflow starts with `version: 2`, every step has a required `next`, and a key the spec does not know is an error. A file with no `version` is format 1: it lists and validates as `upgrade_required` (`cao workflow validate` exits 1), and a run from it is refused with `409` until it is upgraded with the Upgrade button, `cao workflow upgrade <name>`, `cao workflow upgrade --all` or `GET`/`POST /workflows/{name}/upgrade`. The upgrade adds `version: 2` and a `next` to each step, keeps every key format 2 knows, and removes and lists the keys format 1 ignored, a step's `when` included, so the workflow runs the same steps in the same order. It drops comments, because CAO rewrites the file. A run journaled before the upgrade is upgraded in memory the same way and still resumes. CAO versions before this release ignore `version`, `next` and `when`, and run a format 2 file top to bottom, every branch included, so do not run a format 2 file there. A run that sets a loop field now gets `501`. A step with an `output_schema` asks for its answer through `workflow_return` in its first prompt, so its profile must declare `cao-mcp-server`. (#1597)
- The PR review workflow posts a new review comment for each run and never edits the comment of an earlier run. (#1607)
- Require editorial coverage of changed documentation and blog posts in PR review, and use `high` effort for Kiro reviewers and `medium` for voters. (#1608)
- PR review starts with a justification stage (J1 First principles, J2 Design). Only a justified PR gets the line review; otherwise the review stops and publishes the stage 1 result. (#1635)
- PR review check A6 asks for a test for each changed behavior in production code, not for each changed line. (#1637)
- Group `examples/` into `basics/`, `integrations/`, `ui/`, `deploy/` and `showcases/`, each with a README index; `orchestration/` is now `basics/model-mix/`, `flow/` is `basics/scheduled-flow/`, `remote/ec2/` is `deploy/ec2/`, `cao-clusters/kubernetes/eks/` is `deploy/eks/`, and `workflows/pr-health/` is `showcases/pr-health/`. (#1662)
- **Breaking:** The selected terminal in `cao session status --terminal <id> --json` now appears under `terminal`. Migrate scripts that read `conductor` with `--terminal`. The default session status still uses `conductor`. (#1677)
- Docs: the workflow guide now says plainly that an approval does not cover memory content. (#1680)
- Resolve script-workflow memory at admission and freeze the recorded block for every terminal and resume; script terminals skip provider project-file memory writes even when `memory.injection.write_project_files` is enabled, and agent steps after a restart or pre-terminal resume are refused if admission memory changed or cannot be re-resolved. (#1691)
- Make the `pr-review` comment short and plain. The comment gives the result, each finding as problem, impact and fix, the coverage and the unknowns first. It folds the evidence, the adjudicator reasons, the agents, the check notes, the skipped files and the reviewer summaries. The stage 1 table shows only when stage 1 does not find the PR justified or a seat finds a check not met. The agent profiles ask for about 80% ASD-STE100 Simplified Technical English in one or two short sentences for each field. (#1695)
- The CAO Shelf moved from `examples/ui/apps/cao-shelf/` to `apps/cao-shelf/` (`shelf-core/` for the shared package, `kiro-crew/` for the Kiro Crew App, `hermes/` for the Hermes plugin), with its checks in a new "CAO Shelf apps" CI job; run `apps/cao-shelf/kiro-crew/install.sh` to update the Kiro Crew App, and re-point the Hermes plugin links to `apps/cao-shelf/hermes`. (#1698)
- Show the line check table in the `pr-review` comment. #1695 replaced the table with one line that says whether every line check is covered. The Coverage section now gives the status that each reviewer gave each line check, in the full body and the compact body. A review that stops at stage 1 has no line check, so it has no Coverage section and no table. (#1705)
- The Claude Code plan dialog is now reported as waiting with the default screen detection, and AG-UI gives it its own reason, `claude-code:plan_approval`. The legacy footers are the four footers CAO recognised before #1783: `↑/↓ to navigate` (AskUserQuestion), `Enter to confirm ·`, `Esc to cancel · Tab to amend` (2.1.310), and `Enter to select · <keys> to navigate` (the multi-question AskUserQuestion page), in that exact case. AG-UI approve on a `claude-code:permission_request` dialog with a legacy footer (AskUserQuestion is one) is a bare Enter, as it was before. Every other Claude Code approve presses Enter only on a verified row; the trust prompt no longer gets a bare Enter, and a plan dialog with a legacy footer is still walked to its row. The exception is the "Review your answers" page of a multi-question AskUserQuestion: it is `claude-code:unknown_prompt`, its approve is a bare Enter, as it was before #1783, and that Enter submits the answers. The verified rows are: the plan's "Yes, manually approve edits", the trust prompt's "Yes, I trust this folder", or a row that is exactly "Yes" in a permission dialog. The bypass-mode warning offers deny only and the model-upgrade prompt offers no action. See `docs/agui.md`.
- `cao launch` run inside a CAO terminal now records that terminal as the creator of the new terminal, so it can `send_message` to it, and the launch is bounded by the launching terminal's delegation ceiling: it is refused with 403 when the requested tools exceed that ceiling or the terminal has no row on this node. A malformed `CAO_TERMINAL_ID` now fails the launch, and a headless launch from a terminal whose start fails is removed, with its reason sent to the launching terminal's inbox. A new session no longer keeps its first terminal's `CAO_TERMINAL_ID` in the tmux session env; in a session created before this version, a window you open still inherits it, so unset `CAO_TERMINAL_ID` there or recreate the session before running `cao launch`. Restart cao-server after upgrading: an older server ignores `caller_id`, so the launch is neither bounded nor recorded as the terminal's. (#1830)
- The `cao-memory` agent skill is shorter (134 to 82 lines) and teaches technique only: what to save and when, recall cues, when to follow a `memory_related` chain and when to stop, fixing a note found wrong, and a short scope table. Tool descriptions, replies and `docs/memory.md` keep the full contract. A new test fails when the skill names a memory tool, parameter or reply field the MCP server lacks, or when its two copies differ. (#1862)
- Concurrent `send_message` calls from one agent can now reach `cao-server` in either order, so send them one at a time when their order matters. The tool's description now says so. (#1892)
- Improve the comprehension gate: `cao-code-coach` shows the code that each question needs and, after one retest per weak area, lets the user choose how to continue. `cao-supervisor-protocols` assigns one gate for each part of a slice that is too large and routes the results only after every part is certified, skipped, or waived. (#1913)
- Project-scope memory notes are no longer deleted by age: `cao-server` used to delete, at startup, project notes not updated for more than 90 days (types `user` and `feedback` excepted). Project notes now stay until someone forgets them, so the store can grow. Session notes still expire after 14 days (#1329). (#1920)
- The `memory_store` and `store_lesson` tools now ask agents to start a lesson with what to do, in one sentence of at most 160 characters, and to put the background after it, so that short previews such as `memory_related` show the useful part. (#1944)
- The `cao-session-management` skill now tells agents to use `cao setup list` and `cao setup show <feature>` to set up or repair a CAO feature, and to ask the user before each step that changes the system. (#1972)

### Removed

- The Workflows page no longer lists every run on one page: runs show under their workflow, and runs of a workflow that is no longer stored are under Other runs. Workflow messages no longer pop up at the bottom right while the page is on screen; they show in a bar under the tab row. (#1597)

### Fixed

- The pipe-pane liveness watchdog no longer hides a forwarder that stalls mid-burst when the pane settles into a new frame before the next check: a check that saw bytes arrive never strikes, and it moves its healthy baseline only once the FIFO side (the pyte screen, or the normalized raw stream) has reached the pane's trailing rows, with the whitespace-folded fallback match gated by `CAO_PIPE_LIVENESS_FRAME_MATCH_MIN_FOLDED`. Ordinary shell activity costs no re-arm; an in-place TUI repaint (such as the kiro-cli chat UI) can cost one reconciling re-arm when it goes idle, which the replay settles (#711). (#717)
- A script run step refused because its admission memory changed, could not be re-resolved or has an unreadable manifest, or because its run journal could not be read (at the launch guard or the memory check), now says whether to start a new run or retry the step with `cao workflow resume <run-id> --decide <step_id>=rerun`. (#828)
- `cao remote connect --help` now says `--rekey` also replaces an invalid or duplicate pinned host key; `--rekey` shows the old fingerprint of a pinned host key that has a trailing comment; and `cao remote remove` no longer asks to remove SSH entries that do not exist when a CAO marker appears mid-line in `~/.ssh/config`; when that config holds only a CAO end marker for the box, `cao remote remove` keeps the registration, exits 1 and names the file and the marker lines to fix. (#1414)
- An agent or terminal that has finished no longer stays shown as working because of terminal-mode codes that change nothing on screen (seen with Antigravity CLI), and a message that never reached the pane is no longer reported as started. `cao session send --wait` also no longer ends on the previous answer when that message never arrived: the `output_generation` and dispatch boundary the server reports now count only output that changes the screen, like the status stamp. This applies to providers read from the screen; a provider read from raw output (such as Kiro CLI and Copilot CLI, or any provider when `CAO_PYTE_STATUS` is false) still counts every chunk. (#1486)
- The `cao launch --async` help and docs now say that it returns once the server confirms the message reached the agent, a wait that includes provider startup, and that it exits non-zero when delivery fails or is not confirmed; after a cao-server restart, `cao launch` now reports that delivery was not confirmed and that the message may already have reached the worker, where it said "was not delivered" and "Re-assign the task" (#882). (#1493)
- Take the dispatch boundary at the last point before the pane write, which narrows the window in which earlier output can confirm a swallowed submit (#709). On the first-task path, when the only started status was earned from output that landed while the send (the first one or a full re-send) was being prepared, the composer decides: a task still in it gets its Enter, and otherwise the task counts as started and is not typed again. (#1498)
- **herdr: inbox messages are no longer typed into an open Claude Code dialog** (#896). herdr can report a pane as idle or done while an AskUserQuestion, permission or plan-approval dialog is open, and CAO then typed the queued message into the dialog, which took the trailing Enter as its answer. On the herdr backends CAO now reads the pane before typing an inbox message, assign or handoff into a terminal whose provider can recognise a dialog on screen (today Claude Code), and refuses the send while a dialog is open. An inbox message is held as PENDING and delivered after the dialog is answered. An assign or a handoff sent through `POST /terminals/{id}/input` is not held: the assign is reported as not delivered, the input call returns HTTP 409, and it has to be sent again. The terminal's reported status does not change, so `answer_user_prompt` refuses such a terminal and the dialog has to be answered in the terminal itself; the refusal says so. This costs one pane read per delivery to such a terminal on herdr; other providers and tmux read nothing extra, and a failed pane read does not hold delivery. Two AskUserQuestion pages that Claude Code 2.1.330 draws for a call with several questions are now recognised as dialogs, on herdr and in tmux status detection: the question page whose footer reads `Enter to select · Tab/Arrow keys to navigate · Esc to cancel`, and the final "Review your answers" page, which has no footer. A page of that kind taller than the pane read, whose heading is above the first row read, is held too. A hold shows only in the server log: its first refusal is logged at INFO (`Native-status pane check held input to <terminal>`), ERROR (`Failed to send input`) and, for an inbox message, WARNING (`cannot take input yet`), the retries in between at DEBUG, and its end once at INFO. (#1501)
- Fix the headless CI runner (`examples/basics/headless-ci/run.sh`), which exited at its first status poll; it now reads `cao session status --workers --json` and matches CAO's lowercase states. (#1522)
- Codex handoff results no longer include the line Codex writes before it works and the tool activity under it when a turn ran a single command with its output row drawn under it. A turn drawn as bare bullets with no output row, or one where an MCP call or a file edit follows the command, still comes back with that activity (#541). (#1528)
- A workflow run's `GET /workflows/runs/{id}` status now reports `completed`, `failed` or `cancelled` only after that state is durable in the run journal, which is what `GET /workflows/runs/{id}/result` reads, so a client that polls the status and then reads the result no longer sees a finished run followed by `running`. When the journal write itself fails it is still logged and `/result` keeps the run's previous state. Cancelling a run while it is finishing is still a `409`; the detail now reads `finishing` instead of `already <state>` (#1514). (#1541)
- Codex Daybreak and content-filter refusal cells (`ⓘ This content can't be shown`) now end footer-mode turns, extract and classify as `content_filtered` provider errors, and the Daybreak enable picker reads `WAITING_USER_ANSWER`. A retry of the same message that is refused again can still wait for the turn timeout. (#1551)
- Fix Codex CLI 0.174.0 completion detection and response extraction when the idle composer is surrounded by horizontal borders. (#1600)
- Recognize trailing whitespace on See Also headings without dropping authored memory lines. (#1601)
- The CAO window copy (`CAO.app`) is protected against Herdr's own updater: its plist sets `HERDR_APP_NO_UPDATE` for every launch and the folder is flagged immutable, so the updater can no longer swap it for a stock Herdr bundle that the Dock and Cmd+Tab name Herdr; a copy built without this is rebuilt. (#1617)
- Stop a cancelled or superseded queued script workflow run from starting its process when background capacity frees. (#1620)
- Resuming a YAML workflow run no longer fails forever when a step's `when` or `next` case read a kept answer that was never validated: the step that gave the answer runs again first. (#1636)
- Keep a cancel that arrives while a script workflow resume is being admitted, so the cancelled run is not started and the resume gets 409. (#1645)
- Retry a workflow run's terminal journal write up to three times, so a transient failure no longer leaves a finished run reporting as running in the journal; if every attempt fails, the server logs the error at ERROR. (#1651)
- Re-attached terminals now replay their visible viewport so idle agents leave `UNKNOWN` and receive pending inbox messages after a `cao-server` restart. (#1664)
- AG-UI approval cards now classify the reason from the rendered terminal screen, so Claude Code permission prompts that Ink draws with cursor moves, or whose footer is past the last 1024 raw characters, report permission_request instead of unknown_prompt. (#1665)
- Prevent generated message IDs from repeating after the AG-UI session timeline reaches its retention cap. (#1666)
- Tests no longer reach a local server on the default CAO port. (#1678)
- Preserve recorded `--with` packages in local-install reinstall guidance from `cao update`. (#1686)
- Default `GET /agui/v1/stream` now returns HTTP 501 with the `[agui]` install hint instead of HTTP 500 when the optional `ag-ui-protocol` extra is not installed; `?framing=cao-legacy` continues to stream without the extra. (#1710)
- Claude Code: the screen status no longer stays `processing` after its background agents finish, so a "Waiting for N background agents" line left in the transcript no longer holds inbox delivery. While the agent panel below the input box still lists a running background agent, the status stays `processing`. (#1713)
- OpenCode launches no longer fail at startup when an early idle report arrives while the launch shell is still in the foreground (#1582). Once CAO has seen OpenCode in front, a return to the shell fails the start immediately, and a missing `opencode` binary fails at once. (#1739)
- When `cao config set` rejects `memory.vault` or a subkey, it now explains how to edit `settings.json` and check the result with `cao memory vault status`. (#1751)
- Recover inbox messages left unsubmitted in Kimi Code’s boxed composer without appending to an unrelated draft. (#1777)
- In local-token mode (`CAO_AUTH_LOCAL_TOKEN`), Codex agents' in-pane `cao-mcp-server` and `cao-ops-mcp-server` now receive the token, so their API calls are no longer refused with 401. Claude Code and Copilot CLI agents now pass it explicitly as a `${CAO_AUTH_LOCAL_TOKEN:-}` reference instead of relying on the CLI passing its whole environment on (#1776). (#1779)
- Claude Code launches no longer rewrite `~/.claude/settings.json`, except to add a missing `skipDangerousModePermissionPrompt: true` when the launch carries `--dangerously-skip-permissions`; a file CAO can't read, parse, or write is left as it is. CAO answers Claude Code's bypass dialog only when the launch asked for bypass mode and the dialog is on the screen, and Claude Code then writes `true` itself (#1781).
- Claude Code permission prompts (Write, Edit, Bash) are reported as waiting for an answer again. Recent Claude Code versions reworded the hint line under them, for example `tab to amend · ctrl+x r to report unwanted prompt · esc to cancel`; the older wording still works. A hint line that a narrow pane wrapped or cut is recognised too. (#1783)
- A session launch whose tmux read-back fails with an empty `new-session` output or libtmux's "Could not find object" no longer leaves the session behind, so a retry under the same name works. (#1788)
- A Kiro CLI worker is now read as processing once Kiro reports it is working, before it draws its working text, so a worker that has just taken a message is no longer read as idle in that window. (#1804)
- When a session launch's tmux read-back fails, the log and error now name the read-back step, and the error says when the leftover session could not be removed and gives the command to remove it. (#1807)
- Recover swallowed inbox submissions in Qwen Code when the matching draft remains in the current composer, without pasting it again. (#1810)
- CAO leaves `~/.claude/settings.json` unchanged when it holds `NaN`, `Infinity`, `-Infinity`, or a number such as `1e400` or an integer of more than 4300 digits that JSON can't write back, and a profile `mcpServers` number that is not JSON stops the launch with an error instead of writing an invalid `--mcp-config` file (#1820). (#1822)
- `cao_fetch_history` always returned no events because the MCP server read its own empty local ring. It now returns the server's history via `GET /events/history`, forwards `limit` and `kinds`, and returns errors from `cao-server` instead of an empty list. The MCP App event view still cannot call it, because `tools/call` rejects app-only tools for every client (#1821). (#1823)
- A profile whose `mcpServers` holds a non-finite number (`.inf`, `-.inf`, `.nan` or an overflowing float such as `1.0e+400`) now fails to load with an error naming the key path, for every provider, instead of writing `Infinity` or `NaN` into the CLI's MCP config (#1831).
- The headless CI example runner (`examples/basics/headless-ci/run.sh`) now exits 1 when a delegated worker fails or waits for an answer, and after 3 failed status polls in a row, instead of exiting 0 or polling until the timeout. It also waits while a delegated worker is still busy, and exits 0 only after two consecutive polls find the conductor settled and no worker busy. (#1836)
- A memory store update now rewrites a hand-edited topic header (a trailing space, or a line before the id line), so recall no longer shows the old type and tags; a partly failed `memory_restore` no longer returns a `reverse_undo` hint it cannot honour; the EKS example broker forwards `/internal/memory/restore`, `/internal/memory/related` and `/internal/memory/map`, so `memory_restore`, `memory_related` and `memory_map` work on elastic workers. (#1838)
- Report profile model errors in `cao profile validate` and `POST /agents/profiles/validate` before a profile is loaded. (#1846)
- A run-step output-extraction failure now returns a structured 500 detail with `kind: "extraction_failed"` and the worker's `terminal_id`, and `assign` and `handoff` no longer take a terminal id from the text of any 5xx or from a malformed 5xx `terminal_id` field, so a plain-string 5xx (the catch-all 500 or a proxy error) can no longer make a remote handoff delete an unrelated terminal. (#1847)
- A workflow step's ephemeral agent declared without `@cao-mcp-server` now launches on Claude Code with no MCP server: its profile names none and its launch passes an empty strict MCP config, as the documented step-declaration rule says; on Codex, CAO no longer adds its MCP server for such a step. (#1854)
- A fresh Claude Code launch now waits for the empty composer before it counts as ready, so a first-run folder-trust dialog drawn after the Welcome banner is answered instead of timing init out. A fresh screen that shows the banner but no two-rail composer stops waiting one startup idle gap after the banner, not at the init cap. (#1855)
- `cao memory export` no longer drops the text above a heading whose time comes later in it, such as `## Status (2026-01-02T03:04Z)`, in a note with no canonical entry heading. Such a heading is now part of the body, so the note exports and re-imports whole. A loose entry heading must now start with its timestamp, and the text above a heading that starts with a time, such as `## 2026-01-02T03:04Z`, is still not carried, by design. The exported `description` is never a line with no word characters, such as `)` (#1859).
- `render_dashboard`, `render_agent_view` and `render_graph_view` blocked the MCP server's event loop while they waited on `cao-server`, so a slow or unreachable `cao-server` stalled every other tool call. Their HTTP calls now run in a worker thread. `submit_command` got the same change, which takes effect once app-only tools can be called (#1821). (#1882)
- Most `cao-mcp-server` tools blocked the MCP server's event loop while they waited on `cao-server`, so a slow or unreachable `cao-server` stalled every other tool call from the same agent. Their HTTP calls now run in a worker thread. This covers `complete_assignment`, `send_message`, `read_inbox`, `emit_ui`, `answer_user_prompt`, `load_skill`, `list_siblings`, `update_metadata`, the memory tools, `report_outcome`, `list_outcomes`, `store_lesson`, the `workflow_*` tools, the four backlog tools (`backlog_list`, `backlog_get`, `backlog_request` and `backlog_start`, when `backlog.mcp.enabled` is true) and, when tasks are enabled, the task tools. `handoff` and `assign` still block the event loop; that is tracked in #1898. `workflow_run` and `workflow_resume`, which can wait for over two hours, use their own small thread pool (`cao-mcp-long`, 8 threads in each MCP server process) so that long runs do not hold the threads the other tools use, and a WARNING is logged when a call arrives and every thread in that pool is busy. (#1892)
- A plugin's `mcp.json` that holds `NaN`, `Infinity`, `-Infinity` or an overflowing number such as `1e400` is now refused whole with an `mcp.invalid_json` finding that names the key path. NaN and Infinity are not JSON, and 1e400 overflows to infinity, but Python's reader accepts them all. Before, a non-finite value inside a server entry left sibling servers delivered (and, in 1.1.0 `extensions`, that server too). (#1893)
- A terminal journal write that fails now logs a warning for each retried attempt, and its retries stop once one second has passed since the first attempt, so a locked journal no longer adds three full busy waits to `cao workflow cancel`. (#1897)
- A first task whose Enter was swallowed is no longer typed again after the recovery Enter submits it: when the composer showed the task before that Enter and is empty after it, the launch counts as started, even if the turn was too fast to show as processing. (#1907)
- Installing a profile from a slow URL no longer blocks every other request to the server. (#1908)
- An agent can now mark waiting inbox messages as read while it works, and marked messages are never typed into its terminal. The new `read_inbox` MCP tool returns the agent's waiting messages and marks the ones it has dealt with (`POST /terminals/{id}/inbox/messages/read`); reading alone marks nothing. Waiting callers are settled as if the message had been typed. A running agent gets the tool when its own MCP server restarts. A follow-up you send a worker while its earlier message still waits for you is now tracked too, so you hear about it if the worker stops without answering (#1904). (#1921)
- A `COMMIT` that SQLite refused (for example "database is locked" while another process was reading) left its transaction open on the pooled connection: other processes could not write, and the change reported as failed could still be saved later. The main database now rolls the transaction back before it raises the error. (#1934)
- `cao memory heal --apply` now takes each note's lock before changing it, so a save made while heal is changing the note is no longer overwritten or deleted. A note that is being written, or whose lock can't be opened, is skipped and named. (#1943)
- **Claude Code: a dialog row is no longer read as the input box** (#1502). In a named session, an AskUserQuestion with the cursor on "Chat about this" was read as an unsubmitted draft; CAO now reports no composer there. (#1948)
- A finished zombie process no longer blocks the clean-up of ephemeral Kiro homes. Kiro and Grok homes are kept while a zombie process still has running threads. The message about a pending terminal clean-up no longer names a provider. (#1950)
- Recreating a session under the same name now stops the FIFO reader of each stale terminal before deleting its row, and keeps the row when the reader does not stop, so the reader thread and FIFO file no longer outlive the terminal (#1916). (#1953)
- Close the unarmed assign edge and deliver one failure notice when a keyed `expect_callback` terminal create replays after restart recovery marked the initial delivery as interrupted (#1935). (#1954)
- Keep private Kiro and Grok homes when a process environment reads as empty during cleanup, for example while it starts a new program with `exec`. Grok also keeps the home when the process executable or command line reads as empty. (#1957)
- Accept the Claude Code 2.1.354 workspace trust dialog that names a repository ("Yes, I trust this repository") when Claude Code starts in a git worktree. Before, CAO did not answer it and the terminal stayed in `waiting_user_answer`. (#1958)
- After a restart of `cao-server`, agents that wait for a worker still hear from it. Waits that the restart cut off between two steps are started, linked to their reply, reported as failed or closed at startup (#1904). (#1966)
- A new worker's first task is no longer pasted a second time into an input box that already holds it. When Claude Code, Kiro, Codex or Kimi Code had collapsed the long paste and only the Enter was lost, CAO now presses Enter once; if the task still does not start, the caller is told that the box held something (#1933). (#1967)
- `cao memory import --conflict merge` no longer hangs on Python 3.12 when a note already exists. An import no longer starts the LLM compile; a merged note is compacted at its next save, or with `cao memory compact` if its scope is `global` or `project`. (#1969)
- `cao memory delete` and the `memory_forget` tool now take the same per-note lock as a save, so deleting a note while another agent saves it can no longer bring the deleted text back or leave the note listed without its file; a delete that waits more than 2 seconds for the lock changes nothing and reports that the note is busy. Fixes #1937 (#1970)
- `cao memory compact --scope federated` now works, and the command no longer offers `session` and `agent`, which always failed. (#1978)
- When Codex refuses a new worker's first task, CAO reports the CLI error and stops retrying the refused task (#1973). (#1981)
- A scheduled flow whose session ended on its own no longer leaves a reader thread and a FIFO file behind on its next run, and flow recycling keeps the row of a terminal whose reader does not stop so that the stop is retried (#1988). (#1989)
- `memory_recall` tells an agent that calls it from a script to print only one copy of the reply, because the reply holds the same notes twice. Codex often printed both, which doubled the text and could cut notes off (#1976). (#1990)
- A `[CAO delivery failed]` notice about another message no longer ends a wait while the worker's own reply is still queued (#1929). (#1992)
- Remove private Grok and Kiro homes during cleanup even when an unrelated process is just ending: CAO looks at a process it cannot read again for up to 0.2 s before it keeps the home for a retry. (#1993)
- Stop replaying old terminal output to viewers when a surviving terminal prints new output after a cao-server restart (#1997). (#1999)
- When several agents wait for the same terminal and it answers in plain text, each of them now gets the answer to its own question. Before, they all got the last one. If CAO can't tell which question an answer belongs to, the `[CAO auto-forward]` notice says so (#1936). (#2006)
- `cao memory doctor --check recall` prints a large median reply size as plain digits (1234567.5, not 1.23457e+06), and `--check usage` says that its count of lost receipts covers receipts of any kind, not only opened ones (#2018).

### Security

- Update the Rust TUI to serde_json 1.0.157 to fix RUSTSEC-2026-0649 and RUSTSEC-2026-0650. (#1607)
- Refuse ephemeral agent creation from an active workflow step by default; permit explicit operator opt-in with advisory audit metadata. (#1627)
- Limit cargo-deny advisory ignores in `tui/deny.toml` to 14 days, dated from git history. (#1634)
- Clear open CodeQL path-injection and stack-trace-exposure alerts in the API server, and override the docs site's `css-what` to 8.1.0 (CVE-2026-141399/141400/141401; the docs site now needs Node `^20.19.0 || >=22.12.0`). (#1653)
- Move every docs site `domutils` copy to 4.1.2 (CVE-2026-145158, CVE-2026-145164 to CVE-2026-145168) through a private CAO adapter that adds back the names `css-select` 4 and 5 still call. (#1952)

## [2.6.0] - 2026-12-07

- **Kiro CLI: a failed response stream reads as ERROR**. When the response stream of a turn
  fails, Kiro CLI 3.5.0 shows an error text and then its idle prompt. CAO read that turn as
  completed, so a workflow step or a handoff ended as if the agent had answered. A PR review seat
  then showed "the agent did not call workflow_return" as the cause. CAO now finds the two Kiro
  texts for this failure, an unexpected error and a network failure, and the terminal reads as
  ERROR.
- **Approve & run no longer comes back after a run starts**. In the Workflows tab, a started run
  opens its page, and the launcher closed before it saved its cleared state. Going back to
  Workflows then showed the same, already approved plan again, and each click on Approve & run
  started another run. The launcher now clears the approval as soon as the plan is approved, and
  saves its state before the run's page opens. If the resubmit is refused again, it shows the new
  plan.
- **Remote worker status polling no longer overruns `--timeout` by up to 60s** (#1059).
  `FleetClient.terminal_status` now reads with a 5s timeout (the same ceiling the local
  status poll in `wait_until_terminal_status` uses) instead of the module-wide 60s read
  timeout. Each status read stops after 5s to connect and 5s without data, so a stalled
  broker can overrun `cao worker send --timeout` by about 6s instead of about 60s.
- **Workspace split panes fill themselves**. Picking 2 or 4 panes in the Workspace tab now
  shows the session's other agents in the empty panes, in tab order, instead of leaving them
  blank. Panes already showing an agent keep it, and clicking the current layout again refills
  any pane you emptied. Shift+click splits and status polling never fill panes, so a pane you
  close stays empty, and going down to fewer panes (or picking 1 pane) never fills.

- **Code-owner review protects CI policy, release scripts, and trust-boundary code** (#1350).
  Tests pin the owned paths, the active `mypy.ini` settings, and the full ruff
  configuration; root gate configuration files are owned before they exist, and
  the ruff gate reads only `pyproject.toml` and ignores `.gitignore` and `.ignore`
  files; nested ruff configs are owned and ignored.

- **Workflow specs open in a large, readable viewer**. The Workflows page now shows
  Python syntax colouring, line numbers and lint findings in a near-window-size dialog,
  with line wrapping, real browser full screen, and clear Exit/Esc controls.

- **Kiro CLI installs keep the CAO callback tools**. A profile that declares
  `cao-mcp-server` and pins `allowedTools` without `@cao-mcp-server` used to install with a
  `tools` list that hid `send_message`, `complete_assignment`, `workflow_return` and
  `answer_user_prompt`, though the CAO tool gate always allows them. An assigned worker could
  not report back, and a structured workflow step could not return its answer. `cao install`
  now adds `@cao-mcp-server/<tool>` for each of the four the grant does not cover, and the
  delegation ceiling treats them as granting nothing new. Reinstall such profiles to pick
  this up.

- Add the Qwen Code (`qwen_cli`) provider with profile, skill, MCP and model support.

- **kiro_cli (v2 TUI): an open permission dialog reads `waiting_user_answer` in the cases #1426 missed**.
  A dialog Kiro redrew on a tmux attach/resize, or one whose blocked OSC 7501 report the rolling
  buffer had already dropped, read `processing`; so did one drawn below older working text, such as
  the spinner line on screen when the dialog opened or agent output quoting "Kiro is working". An
  approved prompt (blocked report still last, working text after it) now reads `processing`
  instead of `waiting_user_answer`, Kiro's own later report outranks stale dialog text, and the
  "/" command menu footer is no longer read as a blocking selector. v3 status is unchanged. Tests
  replay real 7501 traces (approve, deny, esc, ctrl-c, exit, queue-mode footer).

- **`cao memory show` finds an existing key when recall ranks by BM25** (#1329).
- **herdr backend: event-driven inbox delivery works again on herdr 0.9.x (protocol 22)**.
  herdr ≥0.9 acks a broadcast `pane.updated` subscription but no longer emits it on
  agent-status transitions, so every inbox delivery silently fell back to the 30s
  reconciliation sweep (measured 51s/83s end-to-end on 0.9.5, slower than the tmux
  watchdog). The service now subscribes to
  `pane.agent_status_changed` per managed pane — validated against a live snapshot, because
  herdr resets the connection when a subscription names an unknown pane — while keeping the
  broadcast for older herdr versions, and recycles the connection (one `events.subscribe`
  per connection) when a pane registers later. The subscribe response is now read instead of
  fire-and-forget, herdr's version/protocol are logged (warning outside the tested range
  17–22), and delivery log lines name their trigger (`herdr-event`, `herdr-settle`,
  `settled-sweep`, `reconcile-sweep`, `opencode-poll`) so a dead event path can no longer
  hide. A single event-driven re-delivery loop per terminal carries a message across the
  provider's post-turn flush-wait, offloaded off the event loop and stopping as soon as the
  message lands.

- Add experimental `cao remote` local box registry and read-only prerequisite checks.
- **Workflow scripts with an f-string `step_id` whose own text breaks the step id rule are refused** (#1396).
  A `step_id` must be 1-64 characters from `[A-Za-z0-9_-]`. `step_id=f"review:{name}"` used to pass
  validation and then get a 422 from `POST /terminals/run-step` on every call, since no value of
  `name` can remove the colon. The lint gate now flags it, so `workflow validate`, workflow create and
  update, and `cao workflow run` all refuse such a script before any step starts. A stored workflow
  written that way needs its ids changed. The fan-out example in the `cao-workflow` skill and in
  `docs/workflows.md` used this shape and now builds a valid id from each file name.
- **`cao update` keeps CAO's extras and its `--with` packages when it unpins a version-pinned install** (#1260).
  `uv tool install cli-agent-orchestrator@latest --upgrade` rewrote the receipt with only a bare CAO in it,
  so CAO's own extras (`[agui]`, `[otel]`) and extra packages such as a decider were uninstalled. Both are
  now passed back. If the receipt holds something `cao update` can't pass back (a git, URL, editable or
  marker entry, or index settings under `[tool.options]` alongside any carried package, whose dependencies
  would be resolved without them), it stops before uv runs and prints the receipt path and a command to
  finish by hand.
- **Memory inspection and fixture hygiene are safer by default** (#1329).
  This resolves #861 Q3: CLI list/show and REST list/show no longer increment
  `access_count` unless `memory.non_accessing_inspection=false`; MCP recall
  still counts, while internal recall accepts `record_access=false` for
  benchmarks. Lesson promotion reads `access_count`, so inspection can no
  longer make a lesson promotion-eligible. Long key truncation is visible in
  `memory_store` results and long links resolve through the same sanitiser.
  `cao memory doctor --fixtures` inventories synthetic residue and audit volume
  as a dry-run; `--apply` requires a backup and moves fixture topic files to
  quarantine without deleting them. Audit-log day files are report-only and
  remain in place because they can also hold real events. The test harness now
  refuses unmarked access to a real-home memory directory and relocates memory
  for live-provider test runs.
- **FIFO output readers continue working when a busy server has allocated a descriptor above 1023** (#1350).
- **Memory topics without a canonical entry heading are visible again** (#1329). The
  default-on `memory.parser.lenient` parser accepts a valid topic header with body content,
  including minute-precision timestamps; set it to `false` for the legacy behavior. LLM
  compiles now carry exactly one CAO-owned heading dated by the newest entry, so compilation
  does not refresh a fact's recency. `cao memory repair` indexes fallback-dated topics instead
  of skipping them, while `--apply --add-headings` first writes a `.md.bak` copy and then adds
  the heading. Recency-ranked keyword results can shift because previously invisible notes now
  participate; a later phase adds the BM25 default.
- **Synthetic memory-evaluation arms run with their own CAO settings homes**, so
  future memory phases can measure their setting without changing the legacy baseline (#1329).
- **Synthetic memory retrieval evaluation fixtures and baseline harness** measure
  current-first strictly in every arm: a current note counts only when it
  ranks first in both fixed wiki-listing orders. Tokens per recall can still vary
  slightly by filesystem (#1329).
- **Provider memory file writes now default off** (#1335). CAO delivers each terminal's
  memory without writing it into project files that can be committed. Interactive
  `cao launch` sessions using a runtime start-prompt provider — Claude Code, Codex,
  Kimi CLI, Antigravity CLI, OMP, Grok CLI, MiniMax Code, or Qwen Code — receive it in that
  prompt; orchestrated terminals retain task-aware first-message delivery. Set
  `memory.injection.write_project_files=true` to opt back into the legacy provider-file
  behavior. With `memory.enabled=false`, CAO does not inspect or clean up those files.

- **Memory injection no longer leaves stale provider context or drops a scope behind one
  long note** (#1329). Claude Code, Codex and Kiro provider files receive UTC-stamped
  blocks, including an explicit empty block when no memories are selected. A launch whose
  selected memory body is unchanged preserves the provider file byte-for-byte, including
  its prior stamp, so tracked files do not gain stamp-only diffs. The v1 builder clips an
  oversized first note, continues to later notes that fit, and follows recorded project
  `cwd_hash` aliases. `memory.injection.clear_on_empty` and
  `memory.injection.v1_fixes` both default to `true`; setting either to `false` restores
  its legacy behavior.
- **Docs: the retrospector profile, the `store_lesson` description, the self-learning guides and the `cao-learning` skill no longer say lessons reach future sessions or can be recalled by a curator or supervisor, or that they are injected into new sessions** (#1335, #1329).
  A lesson is found only by the owning agent's `memory_recall` or a promoted `## Learned Patterns` block.
  A supervisor's recall returns only lessons under its own profile, so it tells the worker to recall.
  Lessons live in agent scope, which the session-start `<cao-memory>` block does not include, so an agent
  finds them through `memory_recall` or a promoted `## Learned Patterns` block. Promotion happens only when
  an operator runs `cao memory promote --apply`, and lessons filed under an ephemeral agent's generated name
  are not found by a later one.
- **Approval effect:** This release edits the bundled `retrospector` profile, and bundled profiles are part of every script-tier plan identity, so after upgrading every `plan_id` changes and the first new run of each script-tier plan is refused until you re-approve it with `cao workflow approve <plan_id>`. A run admitted before the upgrade resumes on its frozen `plan_id`, but its next `retrospector` step is refused with "changed after this run was approved", and you start a new run. YAML workflows and runs with approval enforcement off are unaffected. If you ran `cao install retrospector` for a provider, that install saved a local copy of the profile. That copy takes precedence over the bundled profile, so this upgrade and `cao install retrospector` do not change the prompt, and this edit does not change your `plan_id`s. To use the new prompt, install the bundled file by its path for each provider that you installed it for, for example `cao install <CAO package dir>/agent_store/retrospector.md --provider copilot_cli`. Then re-approve, because the new copy changes every `plan_id`.
- **Memory recall can opt into BM25-first query ranking** with
  `memory.ranking.default_sort="bm25"` (#1329). The default remains `recency`;
  explicit `search_mode` and `sort_by` arguments keep precedence, and no-query listings
  remain recency ordered.
- **Codex "Trust this folder?" dialogs (0.156 and later) are accepted before the first input** (#1319).
  Recognise the "Trust this folder?" header and its "enter continue · esc back", "esc quit"
  and "esc cancel" footers while keeping earlier wordings and ignoring dismissed dialogs
  above the composer.
- **dnspython is now 2.9.2 or later** (CVE-2026-128089, HIGH). The floor in `pyproject.toml` and
  the three lock files move from 2.9.0 to 2.9.2, the first release with the fix.
- **`GET /terminals/{id}` reports whether a Kiro terminal passed its identity check** (#1131).
  The terminal now carries `identity_verified`, read from the row the Kiro input gate (#1074)
  already writes: `false` until the check passes, `true` after it, and `null` for other
  providers and for Kiro rows older than the column, never coerced to `false`. A client that
  picks terminals by `status` can now skip a Kiro terminal that reads `idle` but whose input
  CAO refuses. `GET /sessions/{name}` and `GET /sessions/{name}/terminals` carry it too, read
  from the rows they already fetch, and so do the create responses (`POST /sessions` and both
  `POST /sessions/{name}/terminals` routes): `true` for a synchronous Kiro create, which returns
  only after the check passed, and `false` for a deferred one, still being checked. Read-only:
  the gate itself is unchanged.
- **CAO terminals running bash, or zsh set up without its own `HISTFILE`, no longer write
  agent launch commands to your shell history.** Every tmux session, window and pane and every
  herdr pane that CAO creates now gets `HISTFILE=/dev/null` in its environment, set after
  operator-forwarded `--env` values, as `CAO_TERMINAL_ID` is. Your shell config is not changed,
  so a shell that sets `HISTFILE` at startup still records the launch line: stock macOS zsh
  (its `/etc/zshrc` sets `HISTFILE`) and any rc file that assigns `HISTFILE`. The value is set
  on the tmux session CAO creates, so a window you open yourself in that session later also
  inherits `HISTFILE=/dev/null` and keeps no history.
- **`assign` again tells every worker to send its results back with `send_message`** (#1247).
  Since #1247, `assign` left the "send results back to terminal X using send_message" instruction
  out of the task, and returned a note that the worker could not reply, whenever the worker's
  profile named a `provider` and its `mcpServers` did not list `cao-mcp-server`. Providers such as
  `claude_code` load `cao-mcp-server` from the user's own MCP config instead, so a custom profile
  that pins `provider:` lost the instruction for a worker that had the tool. The instruction is
  appended whenever sender-ID injection is on, as before #1247, and the auto-forward fallback
  still covers a worker that does not reply. The `worker_can_reply` query parameter on terminal
  create and the `no_send_message_tool` edge reason are removed; a stored edge with that reason
  reads as `no_callback`.
- **Kiro v3 helpers can admit unlisted kiro-cli versions with an operator opt-in.**
  `kiro.v3_admission: "observed"` borrows the newest same-major schema row
  at or below the probed version, for versions from 2.35.1 to below 4.0.0. The existing
  pending-version opt-in is required when that newest row is pending; CAO never falls
  back to an older verified row. Versions must use canonical ASCII parts of at most six digits.
  The v3 capability probe and every live check remain required before task input;
  each admission logs a WARNING and reports both versions in `launch_notes`. Strict admission stays the default
  and always applies to installed-agent launches.

- **A reconnect no longer loses a tool call's end, and `toolCallName` is `assign`, not
  `OrchestrationType.ASSIGN`** (#1292). On the ambient AG-UI stream, a client that held an `assign`
  or `handoff` call open, lost its stream (an overflow, or a dropped connection) and reconnected
  with `?since=` or `Last-Event-ID`, never got the call's `TOOL_CALL_END` when the receiver's (or
  sender's) `completion` was written during the gap: each connection is a fresh run, the call's
  record was older than the replay, and the run closed only calls it knew. Now, when a
  `completion` or `error`, replayed or live, closes a terminal on a run that never saw a call that
  terminal received or sent, the run announces the call from the event log, with its own
  `toolCallId`, then ends it with `closedBy: "completion"`, as a replayed close of an older
  subagent already announces the `SUBAGENT_STARTED` first. A second call to a worker likewise
  announces the first and ends it with `closedBy: "superseded"`. A client that kept the call open
  dedupes the repeated start by `eventId`, `type` and `toolCallId`. A call an earlier record
  already ended, or one made after the completion, is not announced. If the call's record has left
  the 500-record, 24-hour event log, its end is still not recoverable. Wire-visible: the
  `TOOL_CALL_START` for an `assign` or `handoff` carried `toolCallName: "OrchestrationType.ASSIGN"`
  (the enum's `str()`); it is now `"assign"` or `"handoff"`, as `metadata.cao.orchestrationType`
  already was. The `cao-legacy` framing is unchanged: JSON already wrote the enum as `"assign"`
  there.
- **An off-list `emit_ui` call now shows as refused on the AG-UI stream** (#1158). The caller
  still gets the same 400, and the component still never renders. The server also publishes a
  metadata-only refusal record: the requested name with every unsafe character replaced and a
  short hash always appended (at most 33 bytes, never equal to an allow-listed name), and the
  terminal only if CAO knows it. The props are never read. Repeats are deduped and
  rate-limited per terminal and per server, and folded into a `more_refused` count. Refusals
  hold at most a tenth of the event log, so real events keep their replay horizon; only refusals inside the 24 h window count, and a server warning is logged when that share fills. The visible part of the name is caller text, cut to 24 characters. The record
  goes into the event log, so a reconnect resumes after it, and onto the bus with a new
  `publish_lossy`: it is queued only below half a subscriber's queue, and a real event that
  meets a full queue displaces the newest one, so refusals never cause an overflow
  (`RUN_ERROR cao.stream_overflow`) that the real events alone would not. The operator
  dashboard caps refused entries at 20, apart from real ones. `docs/agui.md` describes the
  record.

- **`assign` and `handoff` now work when the caller can't read the agent store.** A CLI that
  sandboxes its MCP servers (for example kiro-cli with `"sandbox": true`, which hides `~/.aws`)
  made every profile read in `cao-mcp-server` fail with `Permission denied`, so `assign` failed.
  On an OS-level read error the client now fetches the parsed profile from cao-server
  (`GET /agents/profiles/{name}`). The child's allowed tools and its pinned `provider` are worked
  out from that copy exactly as from a local read. Before, a pinned provider could silently fall
  back to the supervisor's. Not-found and parse errors behave as before. The profile reader also
  now treats a permission error as an error on every Python version: Python 3.14's
  `Path.exists()` reports it as "absent", which skipped the fallback.
- **A failed supervisor launch no longer kills the workers in its session** (#1277). While
  `cao launch` waits for its supervisor to start, the pane is already live, so the supervisor
  can assign workers into its own session. When the start then timed out, the rollback killed
  the whole session, workers included, and their launch records said `pane_closed`. Now, if
  other terminals have joined the session, only the failed terminal's window and record are
  removed (on tmux and herdr alike). A session with no other terminals is still removed
  completely. A terminal that dies anyway because another terminal's failed create removed its
  session ends with the new `end_reason` `creator_rollback`. On Claude Code, a resumed launch
  (`--resume-session-id`) is ready as soon as its input box shows, instead of always waiting the
  full `provider_init_timeout`. A supervisor that is processing at the deadline counts as started
  when it was seen ready first or has already made a recorded CAO call.
- **`assign` guarantees a callback by default.** If a worker goes idle without calling
  `send_message`, the server forwards its last response to the caller, labelled as auto-forwarded;
  if the worker is deleted or errors first, the caller is told, and if a message or the task cannot
  be delivered (including a restart before the task was delivered), the caller gets a
  `[CAO delivery failed]` notice. Opt out per call with
  `expect_callback=False`. `send_message` gains `expect_reply` for terminals you did not assign.
  Local assigns only; `target_host` and elastic workers are not covered (#1246). A forward waits
  until the worker has started on the last message delivered to it; a worker that shows no sign of
  work for `CAO_DELEGATION_PICKUP_TIMEOUT_SECONDS` (default 300) after a delivery is forwarded with
  a header saying the message may not have been picked up. With `CAO_EAGER_INBOX_DELIVERY=true`, a
  message can reach a worker in the middle of a turn, and the forward can then send the answer of
  that turn.

- **A hung FIFO-writer test fails in 10 seconds instead of holding CI** (#1251 follow-up).
  `test_stdin_closing_before_any_reader_ends_the_writer` called the writer in-process, so a
  regression to a blocking `open()` would have hung the pytest worker; it now runs the writer in
  a daemon thread joined with a timeout. The Unit Tests job and the CAO MCP Apps job, whose backend
  coverage step runs the same suite, also gain `timeout-minutes: 60`, so any hung test ends the
  job within an hour instead of GitHub's default of six.
- **A failed write of `cao-grants.json` no longer lets a later install remove a key you added**
  (#1289). When a profile dropped an MCP server, `cao install --provider opencode_cli` removed
  the grant from `opencode.json` and then updated the record; if the record could not be
  written (a read-only directory, a full disk) it still listed the removed key, and every later
  install removed a key of that name, even one you had added by hand. CAO now writes the record
  first. If it cannot, the grant is left in `opencode.json` with a warning and withdrawn by the
  next install that can write the record; if `opencode.json` then cannot be written, the old
  record row is put back. A grant that the record does not list, but that plugin-store
  containment proves is CAO's, is still withdrawn at once. If CAO is killed between the two writes, the grant stays in
  `opencode.json` without a record row; delete it by hand.
- **The OpenCode grant writer no longer replaces a damaged `cao-grants.json`** (#1271). When
  the sidecar beside `opencode.json` could not be read as a grant record, `cao install
  --provider opencode_cli` started from an empty record and wrote it back, dropping every other
  agent's recorded grants. It now leaves the file as it is, logs a warning that names it and
  says to repair it by hand (deleting it drops every agent's recorded grants), and does not
  record this agent's grants. The install still completes. A plugin server's grant
  is still withdrawn by plugin-store containment. A reinstall after the sidecar is repaired
  records the servers the profile then names; a profile server's grant (`cao-mcp-server*`,
  say) that was added while the sidecar was damaged, and that the profile no longer names,
  stays until you remove it by hand.
- **`cao install` exits 1 when the install fails** (#1270). It printed `Error: <message>` and
  exited 0, so a script or CI step could not tell a failed install from a successful one. It
  now exits 1 with the same message on stderr, like the rest of the CLI. A script that relied
  on exit 0 after a failed install must change.
- **Keep finished child agents open, for workshops and debugging** (#1225 phase 1). A new
  machine-wide setting, `terminal.keep_finished`, off by default
  (`cao config set terminal.keep_finished.enabled true`). While it is on, a successful
  `handoff` leaves its worker open instead of sending the exit command and deleting it (the
  result says "kept until …" where it would say "was torn down", with `torn_down: false`), and
  an agent's `delete_terminal` on an idle worker whose pane is live keeps it and says so. A
  failed create's retained record (a 424 replay) is never kept. Anyone can then open the
  pane and see what the child did and which tools it called. A reaper tears each kept child
  down the normal way (scrollback and snapshot first, then exit and delete; launch-record end
  reason `kept_expired`) once it has been idle for `idle_window_minutes` (default 60), and never
  while it is working. `max_per_session` (default 5) caps how many a session keeps; `on_cap`
  chooses between tearing down the oldest idle one (`teardown_oldest`, the default;
  `kept_evicted`) and not keeping the new one (`dont_keep`). Operator deletes
  (`cao agent cancel --delete`, `cao shutdown`, the web UI, the API) still delete at once.
  Only the agent side asks for a keep: the `delete_terminal` tool and `cao agent handoff`'s
  own post-success delete send the new `DELETE /terminals/{id}` query flag `keep_if_enabled`
  (always; the server ignores it while the setting is off), and the `handoff` tool asks
  through its run-step request. Workflows, flows, remote workers and the timeout/error paths
  are unchanged. Terminal bodies gain two additive fields, `kept` and `kept_until`, and session
  terminal rows gain `kept_until`; handoff and agent-delete responses can include `keep_note`
  explaining the keep or eviction outcome. The kept fields are `false`/`null` unless a terminal
  is kept, also while the setting is off. `cao session status --workers` shows a `KEPT UNTIL` column only when
  something is kept. With the setting off, every path behaves as before, and only those
  additive fields and the ignored flag differ on the wire. See
  `docs/terminal-lifecycle.md`, which also now says retention is 14 days (it said 7), lists
  flow recycling (no snapshot), and gives the real snapshot directory.

- **Ephemeral assign and handoff relay Kiro launch refusal rules and remedies (#1240).**
  Helper probe refusals are structured and counted in the refusal archive.
  Structured policy messages are bounded and stripped of control characters.
  Other launch failures after a claim return a generic message. Installed-profile
  launches keep their existing errors.

- **Accept kiro-cli 3.1.0 and 2.37.1 as pending v3 versions (#1167).** 3.1.0 maps to
  the statically reviewed `KAS_0_66_91`; 2.37.1 reuses `KAS_0_66_70`. Every agent and
  helper render stays byte-identical. Both remain refused at launch unless the operator
  enables `kiro.v3_allow_unverified_versions`, until the operator checklist
  (OC1–OC19, #1167) passes.
  3.1.0 has captured-help probe coverage; 2.37.1 has schema and launch coverage
  only because no help capture is available.

- **The ambient stream attributes events only to real terminals** (#1232 review). A sender that
  is not a terminal (`operator`, `supervisor`), an `emit_ui` `terminal_id` CAO does not know, or a
  terminal whose invocation already finished no longer becomes a subagent or reuses a finished
  `subagentRunId`; the event stays on the record's session invocation, or is untagged, and keeps
  the sender in `metadata.cao.sender`. `clients.database.terminal_exists` is added for the check.
- **Direct SQLite connections are now closed when their block ends.** `with sqlite3.connect(...) as conn:`
  only commits or rolls back; it does not close, and the connection is in a reference cycle with its
  statement cache, so each such block held a file descriptor on the database until a full garbage
  collection ran. That covered the workflow journal and its event log, the spec index, the approval
  store and the SQLite migrators: 47 descriptors per three-step workflow run with the GC disabled. A
  new `utils.sqlite_connection.closing_transaction` keeps the commit-or-rollback behaviour and then
  closes the connection; every such block in `src/` uses it. Isolation levels, pragmas and timeouts
  are unchanged.
- **A pipe-pane writer no longer outlives its pane when no reader is attached.**
  `utils/fifo_writer.py` opened the FIFO with a blocking `open()`, which never returns while
  nothing has the read end open and never reads stdin meanwhile. A writer started while its
  reader thread had not opened yet, or had exited on an error, therefore survived its pane and
  its tmux server as an orphan. The open is now non-blocking and retried, and while it waits the
  writer exits as soon as tmux closes its stdin. Output written before a late reader attaches is
  still delivered.

- **The CAO Dojo has a recorded, scrubbed AG-UI trace with leak and drift guards** (#1116).
  `examples/ag-ui/cao-dojo/trace/cao-dojo-trace.ndjson` holds three captures (`none`, `approve`,
  `reject`) from a real Claude Code permission prompt, recorded by
  `examples/ag-ui/cao-dojo/tools/record_trace.py` against an isolated `cao-server`. A typed leak
  rule (L1-L14, each mutation-tested) runs at pre-commit; an offline replay (tier 1: the pinned SDK
  models plus upstream `enforceEvents`/`verifyEvents`) runs at pre-push (Python) and in CI (Python
  and node); a keyless `mock_cli` approve/reject/none e2e checks a live recording against the
  committed shape file in the `AG-UI stock-client live (AC3)` job (tier 2). The release path refuses a missing or stale
  trace. `mock_cli`'s scripted mode gains `__mock_approval__`, which holds a prompt until it is
  answered. New `make` targets: `record-agui-trace`, `check-agui-trace`,
  `check-agui-trace-release`.
- **A fourth agent-plugin package, `cao-ag-ui-builder`** (#1116; the name is provisional). It
  ships the `agui-author` skill and no `mcp.json`.
- **A keyed create no longer reveals whether its `idempotency_key` is in use (#944).** The key is
  now stored scoped by the request fingerprint, so a request that reuses a key another, different
  request already claimed gets its own slot. On `POST /sessions` and
  `POST /sessions/{session_name}/terminals` such a request now creates a fresh terminal (201,
  idempotent for its own retries) instead of answering 409, and with `lookup_only=true` it answers
  404, the same as an unused key. Stored key values change, so a keyed retry that spans the
  upgrade creates a new terminal once instead of replaying.

- **Kimi Code 2.3 and Cursor 2026.10.22 replies** (#1149): recognise the new
  submission/trust and coloured-panel layouts, and recover Kimi execution evidence
  after long prompt redraws. Kimi turns that finish without a final text answer
  complete after a short, stable ready interval; fetching their answer still reports
  an extraction error. **Behaviour change:** synchronous `cao session send` exits 1
  when fetching the answer fails, instead of silently exiting 0. Ctrl-C still exits 130.
  Cursor reports an extraction error instead of returning the raw terminal transcript
  when neither the panel nor the legacy separator layout identifies the answer.

- **Breaking: `GET /agui/v1/stream` is now an AG-UI 1.0 conformant run by default, and
  `POST /agui/v1/stream` is added** (#1193). Each connection is one run: `RUN_STARTED` first,
  `data:`-only frames with `type` in the JSON (no `event:` lines), schema field names, integer
  epoch-millisecond timestamps, and a `RUN_FINISHED` `{type: "cancelled"}` close (with
  `metadata.cao.endReason` `max_seconds`, `server_stop` or `source_ended`) or a `RUN_ERROR` close
  (`cao.stream_overflow`, `cao.stream_error`). Sessions and terminals are `SUBAGENT_*` invocations
  (`terminal:<id>`, and `session:` plus a hash of the session incarnation); handoff, assign and
  `a2a_delegation` are attributed `TOOL_CALL_START`/`END` pairs with no `TOOL_CALL_RESULT`;
  `send_message` is `CUSTOM` `cao.message_dispatched`; an error with a terminal is
  `SUBAGENT_ERROR`, one without is `CUSTOM` `cao.error`; a killed terminal or session is
  `SUBAGENT_FINISHED` with `metadata.cao.endReason: "killed"`. The CAO envelope moves under
  `metadata.cao`. The POST takes a `RunAgentInput`, echoes `threadId`/`runId`, refuses another
  protocol major and a non-empty `resume` with `400`, and reads `forwardedProps.cao.since` and
  `maxSeconds`; the GET takes `threadId` and `maxSeconds`. `?framing=cao-legacy` keeps the old
  wire byte-for-byte, with `Deprecation` and `Link` headers; `AguiStreamReader` now requests it.
  A client that listened for named events must switch to `onmessage` and read `type`; the in-tree
  consumers (the EventSource viewer, the CAO Dojo page and its e2e driver, `showcase.sh` and
  `record-demo.mjs`) are updated. On SIGINT/SIGTERM `cao-server` now closes open streams with
  their cancelled close before it waits on connections. A `Last-Event-ID` that names a frame
  synthesized before its record's own frame replays that record whole instead of the whole
  buffer. `verify-ambient.mjs` checks the stream with the pinned `@ag-ui/client` `verifyEvents`
  in the AC3 CI job. Event-log records for a session now carry
  `detail.session_subagent_run_id` (the hashed session id, never the raw incarnation id), so a
  replay keeps each record's incarnation; the AG-UI mappings drop it, and it is visible on the
  MCP Apps `/events` stream as an added key.
- **Run-plane interrupts name the terminal subagent that raised them** (#1193). Each `Interrupt` in
  `RUN_FINISHED`'s interrupt outcome carries `subagentRunId: "terminal:<id>"`, the id the ambient
  stream gives that terminal; it is omitted, never null, when an interrupt has no terminal.
- **The CAO Dojo page follows the AG-UI 1.0 consumer rules.** Every `RunAgentInput` it sends
  declares `protocolVersion: "1.0"`. Its resume list covers every interrupt of the run it continues:
  when that run listed several approvals, a decided card is held until each has an answer, and then
  one resume answers them all, on that run's `threadId`. A run that only collects starts a fresh
  thread, so it never continues past an interrupt it does not answer. The page never abandons a
  prompt on the operator's behalf, because on CAO an abandoned (`cancelled`) entry is a deny.
- **The run plane passes `Interrupt.expiresAt` through when set.** The AG-UI 1.0 field mirrors
  CAO's `Interrupt.expires_at` and is omitted when that is unset. Nothing in CAO sets it today: an
  interrupt expires when its terminal leaves the waiting state, with no deadline known in advance, so
  the key is absent on every current provider. Anything that sets it must use ISO 8601, the schema's
  documented convention.
- **Run-plane events carry only the fields the AG-UI 1.0 schema defines.** `POST /agui/v1/run` no
  longer puts `threadId`/`runId` on `STATE_SNAPSHOT`, `STATE_DELTA`, `STEP_*`, `TOOL_CALL_*`,
  `CUSTOM` and `RUN_ERROR`; only `RUN_STARTED` and `RUN_FINISHED` carry them, as the schema says. The
  undescribed `stepId` on `STEP_STARTED`/`STEP_FINISHED` is gone too: the terminal id now travels as
  `metadata.cao.terminalId` (one nested `cao` object, the shape the ambient stream uses). A client that read `threadId` or `runId` from those events should take
  them from the enclosing `RUN_STARTED`.
- **`GET /agui/v1/capabilities` declares the run plane's AG-UI 1.0 capabilities (#1192).** The body
  is one `AgentCapabilities` object in the 1.0 schema shape: identity, `transport.streaming`,
  `tools.clientProvided: false`, `state.snapshots`, and `humanInTheLoop` with `approvals` and
  `interrupts`. `approveWithEdits` is omitted, because each interrupt's `responseSchema` says whether
  edit is accepted, and `transport.resumable` is never declared. The route sits behind
  `CAO_AGUI_ENABLED` at the `cao:read` floor, like `POST /agui/v1/run`.
- **The ambient AG-UI stream sends generative UI as `CUSTOM` `cao.generative_ui`, not
  `GENERATIVE_UI`.** AG-UI 1.0 has no `GENERATIVE_UI` event type, and its processing rules say a
  producer "MUST NOT emit an event type the protocol does not describe" (`CUSTOM` and `RAW` exist
  for that). `GET /agui/v1/stream` with `?framing=cao-legacy` (the pre-1.0 wire; see the AG-UI 1.0
  entry above for the default) now sends an allow-listed `emit_ui` component as `event: CUSTOM`
  with a spec `CustomEvent` body, `{"type": "CUSTOM", "name": "cao.generative_ui", "value":
  {component, props, event_id, terminal_id, session_name, timestamp, traceparent}}`, the same name
  and value the run plane already used. There is no compatibility flag. A client that listened for
  `GENERATIVE_UI` must listen for `CUSTOM` and read `value` when `name` is `cao.generative_ui`; the
  in-tree consumers (the EventSource viewer, the CAO Dojo page and its e2e driver, and the dashboard
  `showcase.sh` gate) are updated. Off-list components are still refused as `RAW` with
  `rejected_component`. `docs/agui.md` no longer claims that any AG-UI client renders these frames.
- **The `[agui]` extra now needs `ag-ui-protocol>=1.0.0`** (was `>=0.1.19`), because the run plane
  declares `protocolVersion` on `RUN_STARTED` from the SDK's 1.0 constant. An install that pins an
  older SDK now gets a resolver conflict, or HTTP 501 from `POST /agui/v1/run`.
- **A `resume[]` entry for an unknown interrupt id now ends `RUN_FINISHED` instead of `RUN_ERROR`.**
  As AG-UI 1.0 asks, the run proceeds without the entry and CAO logs a server-side warning; an answer
  to an expired interrupt is skipped the same way. A client that used `RUN_ERROR` to detect a bad id
  no longer gets one; it reads `RUN_FINISHED.result.skippedResume` instead, which lists each skipped
  entry as `{interruptId, reason}` with `reason` `unknown` (also used for an evicted id) or
  `expired`. The key is absent when nothing was skipped.
- **`agui_stream.AGUI_GENERATIVE_UI` is removed from `__all__`**, and the constant itself is gone,
  because the `GENERATIVE_UI` event type it named is no longer sent. Use `AGUI_CUSTOM` and
  `CAO_GENERATIVE_UI_EVENT_NAME`.
- **Fix: a Kiro v3 launch no longer refuses every time while `cao-mcp-server` is still
  connecting** (#1167, #1218). Kiro v3's `/mcp` panel is a snapshot taken when it opens, so
  reading an already-open panel again could never show a server that connects after that. CAO
  now closes and reopens `/mcp` while a server is still loading, until every server is running or
  `provider_init_timeout` has passed since the first open.

- **Kiro ephemeral helpers on v3** (#1167 Phase 2, #1074 phase 5; preview, pending the operator
  checklist). `kiro_cli` can now be listed in `ephemeral.allowed_providers` (an operator opt-in; the
  default stays `claude_code`), and a create reports `enforcement: "hard"`. A Kiro helper is not yet
  a `provider.route` target: a set naming `kiro_cli` refuses with
  `policy_config_error:provider_route`. Helpers run on the v3
  engine only (`engine=v2` refuses), each from its own CAO-owned `KIRO_HOME` under
  `$CAO_HOME_DIR/ephemeral/kiro/<terminal_id>/`, created after the bind and before the window. The
  agent file is the same universal file `cao install --engine v3` writes, for the helper's tools plus
  `@cao-mcp-server`, with a tool-less universal `cao-null` default; both pass CAO's v3 validator and
  are sealed read-only. CAO never changes `~/.kiro`: it only checks whether Kiro's two legacy-copy
  sources and their markers exist. An unlistable empty `powers/` placeholder stops Kiro's powers copy,
  and a helper is refused when Kiro would copy an unmigrated secret store. After the header, a changed
  placeholder or a new marker refuses before any task, and so does a workspace check that now also
  refuses the home folder itself. `/tools` and `/mcp list` are held to the helper's own file. The
  command assigns `KIRO_HOME` and runs one absolute kiro-cli, the one the probe ran. Release stops
  every process whose `KIRO_HOME` is the home, records what changed, and removes the home. When a
  process cannot be proven gone, the home stays and the operator retries the delete; the sweep
  removes it only once the terminal row is gone. Installed Kiro launches are unchanged.

- **Kiro helpers: `effort: "auto"` is decided at launch** (#1167, #1083). A Kiro helper with
  `effort: "auto"` now asks `effort.route`, as Claude Code and Codex do, and the decided level
  reaches kiro-cli as `--effort` for that launch only. An unusable answer runs the stored effort,
  and the decision record names the reason. kiro-cli checks the decided level against the model, as it
  does a stored effort, and a launch it refuses is not retried on the stored effort, so keep
  `min_effort` and `max_effort` to levels your Kiro models accept. Installed Kiro agents are unchanged.

- **Ephemeral helpers can be matched to your models from task features** (#1199, off by default,
  provisional). A decider can size a helper but can't tell which of your models suits the task.
  With the new `task.features` switch on, CAO asks a decider that declares them four fixed yes/no
  questions about the task (`task.long_context`, `task.deep_reasoning`, `task.read_only` and the
  advisory `task.needs_network`), in one request beside `model.route`'s, with the same task text
  and nothing new. CAO then matches the answers locally to the models you declare under
  `decisions.match` in `settings.json`, which is never sent anywhere. The match may raise a
  helper's tier up to `ephemeral.max_tier`, never below the decider's size answer, and, with
  `provider.route` bound to the built-in `match` answerer, pick the CLI within your declared
  equivalence set. It never widens the options, never takes a model outside `model_tiers`, and
  never touches tools. #810's rule is amended for this, for the tier only: a decider still can't
  raise a tier, providers or tools, and CAO's own match may raise only the tier, to a declared
  model and up to `ephemeral.max_tier`. `needs_network` only adds a hint to the delegation note. Any
  doubt runs today's choice. Shadow records the would-be match. Records gain eight nullable
  `match_*` and `catalog_*` columns (an additive migration), and the new
  `cao decisions match show`, `check` and `explain` explain every pick. With today's capability
  table no equivalence set validates, so only the tier half routes until a second `hard` or
  `sandboxed` CLI is available. See
  [Matching helpers to models](docs/decisions.md#matching-helpers-to-models).

- **Kiro v3 engine, opt-in preview** (#1167). `--engine v3` (alias `kas`) on `cao launch`, the
  API, profiles, flows and workflow steps, and `cao install … --engine v3`, which writes one
  universal agent file with v3 tool exclusions and deny rules. A v3 launch is refused before
  anything is allocated unless the kiro-cli version is supported, the agent file on disk is CAO's
  own render for its grant, `KIRO_HOME` is the default, `CAO_AGENTS_DIR` (if set) is
  `~/.kiro/agents`, and the workspace's `.kiro/` holds no configuration; after the header, CAO
  reads `/mcp` until no server is loading, then `/tools`, before any task. **Not yet a
  supported configuration:** v3 support is claimed only once the live operator checklist has passed.
  A kiro-cli version still pending operator verification (2.36.0, 2.37.0, 2.37.1, 3.0.0 on
  `@kiro/agent` 0.66.70; 3.1.0 on 0.66.91) refuses unless the operator sets
  `kiro.v3_allow_unverified_versions: true` (provisional, for running the checklist on it); such a
  launch logs a warning and its response carries `launch_notes`.
  Also: `cao launch` now shows the server's refusal reason instead of "Failed to connect", and the
  memory wiki compiler's Kiro call pins `--agent-engine v2`.

- **Kiro v3 reads a `/tools` list longer than the pane** (#1167). Kiro shows as many rows as fit,
  the pane's height minus nine (at least five), with `↓ more` below them. A helper with `fs_read`
  and `@cao-mcp-server` already has 36 tags, so on a pane under 45 rows tall every v3 launch of it
  was refused with `kiro_v3_tools_mismatch: unrecognized row '↓ more'`. CAO now presses Down, the
  only key it sends into the panel, once per screen. Each new screen must be the last one moved by
  exactly one row, and the joined rows must hold every row the title declares, each once, before
  the grant check. Kiro draws a scrolling panel taller than the pane, so its title sits in the
  pane's scrollback: every `/tools` read is now the pane plus its recent scrollback (on tmux the
  pane and 100 lines above it, on herdr the last 100 lines). The read must hold exactly one
  `/tools` title, with nothing but blank rows below the panel. Nothing is loosened: a skipped,
  changed or hidden row, a duplicate, a wrong count, a second title, text below the panel or a
  dialog refuses (no key is ever sent into a dialog). After Escape, CAO now checks on the pane that
  the empty prompt is back, as after `/mcp`. The read is bounded by `provider_init_timeout`, which
  it shares with the final prompt wait, so a successful v3 init stays within about 4T+19.5s of
  waits, plus about 60 backend calls (`utils/init_allowance.py`). Each call is several tmux or herdr
  processes, about 0.1s idle (estimated) and 0.2s under load (measured), so the proof prices them
  at 0.25s: the client's
  wait covers a worst-case successful v3 start only up to a `provider_init_timeout` of about 90s,
  and above that, on a heavily loaded machine, `cao launch` can report a failure while the server
  goes on to start the agent (a documented gap; the default 60s has about two minutes spare). A
  scrolling panel refuses in a herdr
  pane over about 97 rows, and in a pane under 12 rows: Kiro keeps the old rows above the pane by
  default, so after one Down the read no longer follows the last screen. The
  layout, scroll rows and keys are taken from kiro-cli 3.0.0's bundled terminal UI, the same as
  2.37.0's, and no scrolled panel has been read end to end live yet. See "How CAO reads a long
  tool list" in `docs/kiro-cli.md`.

- **Kiro's identity check reads headers with effort and thinking columns, and refuses the v3
  `Default` fallback** (#1167). A Kiro header with extra columns between the model and the context
  gauge, such as `<agent> · claude-haiku-5.5 · low · ◔ 2%` on the v2 engine with `--effort`, or
  `<agent> · <model> · thinking · low · ◔ 1%` on v3 with a pinned thinking model, used to read as no
  header, so the launch was refused as `header_not_found`. Up to three short extra columns are now
  read. The v3 engine's fallback agent, `Default` (`default` in its notice), has read, write, shell
  and web tools; a header naming it, or an explicit request for it, is refused like `kiro_default`.
  A launch is also refused, before any task is typed, when the screen shows kiro-cli's notice that
  it did not load the requested agent (`agent "<name>" not found, using "kiro_default"` on v2,
  `… using "default"` and its variants on v3), even under a header that names that agent; a notice
  naming another agent leaves the header to decide. Elided and wrapped names still refuse. See
  `docs/kiro-cli.md`, troubleshooting item 7.
- **Kiro launches refuse an agent that kiro-cli would not run** (#1074). kiro-cli does not fail on
  an unknown `--agent`. It prints `agent "<name>" not found, using "kiro_default"` and starts its
  built-in default agent, which has every built-in tool, so launching a profile that was not
  installed for Kiro, or whose agent file did not load, ran unrestricted. If a Kiro launch is now
  refused, the remedy is `cao install <name> --provider kiro_cli`, then retry. Every `kiro_cli`
  launch refuses an agent that none of the agent directories CAO searches defines, before any
  terminal exists (`400`; the directories searched go to the server log, not the response). It also
  refuses a pane whose TUI header rows do not all name the requested agent, before any task is
  typed; an elided or wrapped header name, or a pane left in plan mode, never counts as the agent. A
  Kiro terminal now takes typed input (`/input`, `/key`, `/exit`, `cao session send`, inbox delivery,
  MCP `answer_user_prompt` and AG-UI) only once CAO has recorded that its header check passed. While
  it is still starting, input is refused and queued inbox messages wait; `/terminals/run-step` on
  such a reused terminal answers `409` `identity_pending`, retryable. A Kiro launch whose startup
  ended without that record -- a refused identity, a timeout before the header was read, a server
  restart mid-start -- has its window closed, even a deferred launch with no caller whose failure
  record is kept (if the close cannot be confirmed, input to it stays refused). A Kiro terminal
  verified before a server restart still accepts a re-sent task, and other providers are unchanged.
  Kiro terminals launched before this change are not re-verified and keep their windows: they keep
  accepting input unless they carry a startup failure. A correctly installed profile launches
  exactly as before. **Behaviour change:** Kiro launches of a profile not installed for `kiro_cli`,
  or of a Kiro built-in agent, are now refused; `cao launch --memory` on Kiro reports the
  `memory_manager` sidecar as `refused` unless it is installed for Kiro; and with `CAO_AGENTS_DIR`
  set in the server's environment outside `~/.kiro/agents` and `$KIRO_HOME/agents`, a launch now
  fails at the header check, after kiro-cli has started (`cao-server --agents-dir` instead fails
  early, as `agent_not_found`). **Not closed by this change:** the `/ws` web terminal drops the
  attached pane's own keystrokes the same way, and refuses attaching to a pane whose runtime was
  already reclaimed, but `/ws` is a full tmux (or herdr) client of the whole session, so its prefix
  keys, mouse and command prompt can still reach another pane in that session, including an
  unverified one. That gap predates this change and is tracked as a follow-up. See
  `docs/kiro-cli.md`, troubleshooting item 7.
- **Hierarchical robot factory example** (`examples/robotics/hierarchical-factory/`): a
  simulation-only factory floor in MuJoCo, run by four CAO agents in two layers. A supervisor assigns
  three team managers with `assign`; each manager runs its own team of Open Duck Mini robots (a serial
  queue of 3, two parallel assembly lines, and a 4-robot formation that spins, turns, and runs to the
  dock) through scoped MCP tools and reports with `send_message`; the supervisor balances the line when
  a team blocks. Per-team credentials; managers hold only `@cao-mcp-server/send_message`, so CAO
  refuses them `assign` and `handoff`. A loopback-only controller with a read-only live view, operator
  stop, recorded frames and a GIF, a pinned and hash-checked download of the Open Duck Mini model, and
  a `Robotics factory example` CI workflow. No CAO core change.

- **Breaking: CAO now requires Python 3.11 or later** (CVE-2026-114605). dnspython, which CAO pulls in
  through fastmcp, pydantic and email-validator, fixes CVE-2026-114605 (HIGH) only in 2.9.0, and 2.9.0
  requires Python 3.11. Python 3.10 reached end-of-life on 2026-10-01. `requires-python` is now `>=3.11`,
  release wheels build on `cp311`, and CI no longer tests 3.10. On Python 3.10, keep using the current
  release or upgrade the interpreter. The docusaurus lock also moves `qs` to 6.17.0 (CVE-2026-110816), and
  its override floor is now `^6.16.1`.

- **`POST /agui/v1/run` refuses a `resume[]` it cannot process** (#1107 follow-up). When the server
  started with the AG-UI surface off and it was turned on later, no approval bridge exists, so the run
  skipped every `resume[]` entry and still reported `RUN_FINISHED` `success`. The route now answers
  HTTP 404 "Approval bridge not initialized", as `POST /agui/v1/interrupts/{id}/resume` does. A run
  without `resume[]` is unchanged. The documented request bodies now include the required `messages`
  and the AG-UI 1.0 resume entry shape, and the docs no longer say the run plane streams live frames.

- **`POST /agui/v1/run` now ends its response after `RUN_FINISHED`** (#1106, ag-ui-protocol/ag-ui#2216). A
  run with nothing pending, or one whose `resume[]` resolved the last pending interrupt, used to stay
  open forever. The route handed the run plane the whole-fleet SSE bus, which never ends, and nothing
  in that loop could finish the run. A stock AG-UI client completes a run only when the body ends, so
  `runAgent()` never resolved. The route no longer passes the fleet bus. Every run now ends with
  `RUN_STARTED`, `STATE_SNAPSHOT`, then `RUN_FINISHED` (`interrupt` while approvals are pending,
  otherwise `success`) or `RUN_ERROR`. After `resume[]`, `success` means the decision was delivered,
  not that the agent finished; a later prompt surfaces as an interrupt on the next run. Live fleet
  activity stays on `GET /agui/v1/stream`. `RunAgentInput.messages` is still not read.

- **Claude Code 2.1.310 tool-permission prompts are detected as `WAITING_USER_ANSWER`** (#1106; related:
  #405). Bash "Do you want to proceed?" and Write "Do you want to create <file>?" dialogs now render
  the footer `Esc to cancel · Tab to amend`, which no existing pattern matched, so the terminal stayed
  `processing`: no AG-UI interrupt was raised and inbox delivery could type into the dialog. The new
  pattern arm is anchored to the same-line `·` chrome, so completed prose that mentions the phrases does
  not match. Fixtures are real `tmux capture-pane` frames from 2.1.310 under `--permission-mode default`.

- **A plan approval now names the working directory it was granted for, not just its path** (#827,
  #1000). A path is not an identity. Move a non-Git working directory away, put a different directory
  at the same path, and every value the plan identifier recorded was byte-identical, so the
  replacement ran under the first directory's approval. A non-Git root now contributes its device and
  inode (`st_dev`, `st_ino`) to the `plan_id` and to the per-run launch guard: the next run of a root
  that was moved or renamed away and replaced, or whose path now carries a different mount, is refused
  until re-approved, and a root swapped that way while a run is in flight stops that run's next agent
  step with `plan_inputs_changed`. This does NOT catch a directory deleted and created again at the
  same path: ext4 and XFS reuse the inode number just freed, so the recreated directory can get the
  same pair back and keeps the approval, the same as a rewrite of its contents does — recorded under
  "What an approval does not cover" in `docs/workflows.md`, with a stronger identity tracked in #1050.
  A Git root's `plan_id` is deliberately unchanged, because its
  identity is the commit plus the worktree digest, so two checkouts in the same state still share one
  approval. Where the filesystem supplies no usable inode (some network mounts, container overlays,
  Windows volumes with no file index), CAO falls back to the previous path-only identity rather than
  refusing the run, and records the fallback instead of skipping it: the manifest carries
  `repo_baseline.root_identity.bound: false` with a closed reason, the server logs that reason with no
  path, and the unbound marker is part of the `plan_id`, so the weaker binding is visible in the
  identifier an operator approves.

- **A Git working directory replaced under a live run is now caught too, with no change to any Git
  `plan_id`** (#827, #1051). A Git root's identity is its commit plus worktree digest, which settles
  the case across runs — a different checkout at the same path is a different plan. It does not settle
  it *within* a run: nothing recomputes the `plan_id` once a run is admitted, so `git worktree remove`
  followed by `git worktree add <same path> <other branch>` during a long step, or a re-clone at the
  path, left the script running in the old directory while every later terminal started by path inside
  the replacement checkout, under the original approval, with nothing refusing it. The per-run launch
  guard now records the device and inode for either kind of root, from the same single `stat` the
  identifier used. That pair never reaches `plan_id`, so **Git identifiers do not move and existing
  Git approvals stay valid.** A run admitted before this change carries no pair for a Git root and
  keeps launching its remaining steps unchecked.

- **A resume verifies the working directory before it re-drives anything** (#827, #1051). The root
  comparison lived at agent launch, so a resumed run reached it only when it started a *new* agent
  step: the script code before that step ran in the replacement directory, and a resume whose
  remaining agent steps were all replays ran to completion there. Resume admission now does the same
  comparison, after the approval gate and **before** the generation bump and before any recovery
  decision is written, so a refused resume changes nothing and leaves a still-live process for that
  run alone. `POST /workflows/runs/{run_id}/resume` answers `409` with
  `{"kind": "plan_inputs_changed"}`, the same shape the agent-step route already returns; it
  previously had no arm for this refusal. A resume whose directory never moved is unaffected, and so
  is a run admitted before the root binding existed.

- **A removed working directory gets its own refusal instead of being called a replacement** (#1051).
  A bound root that is deleted, or whose `stat` fails with `EACCES`/`ESTALE`, could not be shown to be
  the approved directory, so the guard refused — correctly — but under the "the directory at that path
  has been replaced; start a new run" text. Starting a new run in a path that does not exist then
  fails with `422`. The two states now say different things, and the refusal for a missing root tells
  the operator to restore it.

- **Breaking / migration:** every plan whose working directory is outside Git gets a new identifier
  and is refused once, until re-approved under it (#827). The `plan-v2` scheme is not bumped: the
  field set is unchanged and the root identity is new content inside the existing repository-baseline
  field. Plans in a Git working directory keep their existing identifiers. A run already admitted and
  left resumable keeps launching its steps, because a `launch-guard-v2` record written before the
  binding carries no root identity and is checked without it rather than refused.
- **Decision points say when a decider keeps failing, and records carry their target kind**
  (#1067). The server logs one warning when a decider starts failing at a point (`timeout`,
  `error`, `invalid_answer`, `no_answer` or `decider_unavailable`), at most once a minute for
  each decider, point and reason, and one line when it answers again. These lines name only
  the decider, point and reason. The server also logs its resolved threshold, timeouts, point
  states and deciders at startup and when they change. `cao decisions status` adds
  `decider_status`: each decider's last outcome, reason and time, and its counts by reason over
  the last 24 hours, read from the database read-only. `decision_records` gains a nullable
  `target_kind` column (`installed`, `ephemeral` or `workflow`); existing rows stay null.

- **Ephemeral agents: startup and periodic sweeps, a live-name cap and retention** (#1079).
  cao-server now collects expired and abandoned ephemeral names. It sweeps once at startup,
  before serving requests, then every `ephemeral.sweep_interval_seconds` (default 300).
  A sweep collects pending names past their TTL or whose creator terminal is gone, lapsed
  claims past their TTL, and launched names with no terminal row. For those, periodic sweeps
  wait `ephemeral.launch_grace_seconds` (default 600) after the bind; the startup sweep
  doesn't wait. Claims inside their lease and launched names whose terminal exists are never
  touched. Failed file deletions are retried. Live files left by a crashed create are deleted
  under a lock shared with creation, once older than the launch grace. The live-name cap is
  opt-in: `ephemeral.max_live_per_session` defaults to 0 (no cap), so existing users see no
  behaviour change. Set it, for example to 32, to cap pending, claimed and launched names per
  session; a create over the cap is refused with `max_live_exceeded` before anything is
  written. A create that can't take the store lock is refused with `store_busy` (503), or
  with `store_lock_unavailable` (503) when the lock is unavailable — for example, no `flock`
  support, or the lock file can't be created, as on a read-only home. After
  `ephemeral.retention_days` (default 14), a collected name's archive and then its registry
  row are deleted, but only once its terminal and live files are gone. Earlier releases kept
  them forever. All four defaults are provisional, and the feature stays off by default.

- **Inbox deliveries confirm the submit and recover a swallowed Enter** (#78). A delivery is
  paste, delay, Enter; when the TUI swallows the Enter the message sat unsubmitted while the
  terminal still read IDLE, so the sender waited forever and the next message was pasted on top
  of the first. The inbox now waits for a post-dispatch started status and, when it does not come,
  sends a bare Enter if the provider can read its composer (`codex`, `claude_code`, `kiro_cli`),
  re-sends in full only when the composer is known to be empty and the provider has a direct
  probe, and otherwise logs the drop. A dropped delivery holds that one terminal's inbox for up
  to 24s; other terminals, the sweeps and the inbox POST are not held. New env var
  `CAO_INBOX_SUBMIT_CONFIRMATION` (default `true`) turns the confirmation off.

- **The MCP server sent no bearer on 14 of its calls to the local API** (#990). Ten
  `requests` calls in `mcp_server/server.py` reached scope-guarded routes with no
  `Authorization` header, so on an auth-enabled server each one got `401`. Two were
  fail-closed authorization lookups whose 401 surfaced as a refusal: `list_siblings` and
  `update_metadata` refused a profile that holds the `discovery` grant, and
  `answer_user_prompt` refused everyone. All fourteen sites now use the existing bearer
  helpers; a call-site census test keeps the rule enforced. No change when auth is off.

- **Breaking / migration:** workflow approval enforcement now defaults ON for script-tier runs
  (#583 Bolt 3) (#699). The first run of each script plan is refused until
  an operator runs `cao workflow approve <plan_id>`; operators choosing the previous behaviour set
  `workflow.require_approval: false` in `settings.json`. Script runs journaled before this upgrade
  cannot launch further agent steps while approval enforcement is on; start a new run. With
  approval enforcement off, those runs continue. Plan identifiers used the `plan-v1:` scheme; see the
  `plan-v2` entry below.

- **Breaking / migration:** a fresh script run now executes a private copy of the approved source.
  Modules beside the spec are not importable and `__file__` names the copy; this matches resume.
- **Breaking / migration:** reserved ephemeral names are refused as fresh script-run agent steps
  while approval is enforced: they have no installed definition for the launch guard to digest. The
  ephemeral namespace is also outside the `plan-v2` profile-set digest by design: those profiles are
  created by the run after admission and are bound on their own path.
- **Breaking / migration:** non-Git roots now bind the directory's canonical path into `plan_id`.
  Moving or renaming such a directory requires a new approval; Git-repository plan identifiers are
  unchanged.
- **Breaking / migration:** plan approval binds the script source, its resolved inputs, the working
  directory's state (the Git commit and worktree, or the canonical path of a non-Git directory) and,
  since `plan-v2`, the installed agent profile set. It does not bind memory content (#828), the
  managed `.env` values a profile references, installed skills, agent-plugin MCP servers for the
  providers that receive them at launch (`with_plugin_mcp`; for Kiro and OpenCode `cao install`
  writes them into files that are bound, so an agent-plugin change moves `plan_id` there), the Kiro
  `resources` files and global `mcp.json`, or a same-name profile shadowed in a lower-priority
  directory: a later run of an approved plan uses their current content.
- **Breaking / migration:** script-run plan identifiers move from `plan-v1:` to `plan-v2:` and now
  bind the installed agent profile set — every installed profile's source text plus the files
  `cao install` wrote for it (the Kiro agent JSON, the Copilot and OpenCode agent files, the shared
  OpenCode `opencode.json`, the installed context copy) — because a step's system prompt and tool
  policy come from those files, not from the script (#827, first acceptance criterion). Every stored
  `plan-v1` approval stops matching: the first new run of each plan is refused with its `plan-v2`
  identifier until an operator approves it again. A run frozen and approved before the upgrade still
  resumes on its stored `plan-v1` identifier, and its launch guard record (which has no scheme
  marker) keeps checking each agent launch under the rule it was admitted with, the profile text
  alone; new runs record `launch-guard-v2`.
  Editing or installing any profile, and a CAO upgrade that changes a bundled profile, moves every
  `plan_id`. An entry the launch path cannot serve (a symlink leaving the store, a `..` name) is
  digested by name only; a profile store CAO cannot read refuses the run as `profiles_unreadable`.
  Binding the project root by device and inode (#827, second criterion) is not part of this change.

### Added

- Ephemeral agents accept `provider: "auto"` (#1099, provisional). Create resolves it to the creator's provider, the fallback that the response, the registry row, the live profile and the archive keep. At launch, after the claim and before the bind, `assign` and both `handoff` paths ask `provider.route` first, within the options CAO computes from the fallback's `ephemeral.provider_route` set, then ask the other `auto` fields for the provider it chose. On, a confident answer among the options runs the launch on that provider through its launch plan only: its own tier table maps the model and the plan carries the effort; nothing shared names it, and the decision record, the terminal, the archive's `bound` event and the launch record name the provider that ran. A pre-bind recheck refuses a decided provider the policy no longer allows with `policy_changed_since_create:<rule>`, including the new `provider_not_equivalent`, and collects the name; no other provider is ever tried, and a launch that fails before the bind for any other reason (the node cap, the delegation ceiling, the owner's own 400, a lapsed lease, a crash) leaves the name pending with its stored values. `claim_lease_seconds` counts one more wait. The claim response gains `provider_auto`, and for an `auto` claim the MCP helpers shape text the same way whichever CLI runs: the default `handoff` always adds the `[CAO Handoff]` banner, `assign` drops the sender suffix from an `@`-leading task, and the `handoff` success message names no provider. With today's providers nothing is routed, since no set validates.

- Ephemeral settings accept `ephemeral.provider_route.equivalent` (#1099, provisional): disjoint sets of providers a decider may choose between for a `provider: "auto"` spec, empty by default. A set names two or more supported providers that `provider.route` can route to (not `kiro_cli` yet) and never mixes an `advisory` provider with a `hard` or `sandboxed` one; any other block, including an unknown key inside it, refuses every create and claim with `policy_config_error:provider_route`. With today's providers no set validates. The create response's `enforcement` now comes from one label helper that the validation reads too.

- Decision points gain `provider.route`, "Which CLI should run this task?" (#1099). It is off by default. CAO computes its options for each launch and sends them as `DecisionRequest.options`, which is null on every other point's request; `CONTRACT_VERSION` is unchanged, but a decider that sends the whole request now sends one more `"options": null` key. An answer outside the options falls back as `invalid_answer`, and a launch with one option asks nothing and records the new reason `single_option`. The fallback source `creator` names the creator's provider. Records gain three nullable columns, `options`, `fallback_enforcement` and `applied_enforcement`, written only on `provider.route` records; the upgrade adds them without a backfill. The launch plan carries a decided provider that differs from the fallback. A decider that declares every point is asked `provider.route` once it is on.

- Ephemeral agents accept `effort: "auto"` (#1083). At launch, after the claim and before the bind, `assign` and both `handoff` paths ask `effort.route` for that name only; explicit and omitted efforts never ask. Off and shadow launch on `ephemeral.default_effort`; on passes a confident answer, capped into `[min_effort, max_effort]`, to the provider for that launch only, as for the decided model, and falls back on any unusable answer; the live profile keeps the stored effort. `auto` needs both `ephemeral.min_effort` and `ephemeral.max_effort` (`auto_requires_bounds`). With both fields `auto`, `model.route` and `effort.route` are asked in turn, and `claim_lease_seconds` must be at least `2 * decisions.on_timeout_ms / 1000 + 30`. The `auto_requires_decision_platform` refusal is retired.

- Ephemeral agents accept an optional `ephemeral.min_effort` floor (#1083). An explicit effort below it refuses with `effort_below_policy`, and a stored effort or provider default below a floor raised since create refuses at claim with `policy_changed_since_create:effort_below_policy`.

- Decision policy bounds take an optional effort floor (#1083, #810): an explicit effort below it is refused as `below_floor`, and a decider answer below it is capped up to it. The launch plan carries an on-mode `effort.route` answer, applied or capped. Providers declare `honors_effort`; only Claude Code (outside a native agent), Codex and Kiro helpers do, and `effort.route` is recorded as `not_honored`, without asking, for any other provider.

- Ephemeral agents accept `model_tier: "auto"` (#1068). At launch, after the claim and before the bind, `assign` and both `handoff` paths ask `model.route` for that name only; explicit and omitted tiers never ask. Off and shadow launch on `ephemeral.default_tier`; on applies a confident answer capped into `[min_tier, max_tier]`, and falls back on any unusable answer. `auto` needs both `ephemeral.min_tier` and `ephemeral.max_tier` (`auto_requires_bounds`) and a `claim_lease_seconds` of at least `decisions.on_timeout_ms / 1000 + 30`. The ephemeral archive records the decision record ids.

- Decision policy bounds take an optional model tier floor (#1068, #810): an explicit tier below it is refused as `below_floor`, a decider answer below it is capped up to it, and mappings are required from the floor to the ceiling. A delegation to an ephemeral target can carry the creator's description, redacted, in `profile_description`.

- Ephemeral agents (#801) accept an optional `ephemeral.min_tier` floor. An explicit tier below it refuses with `tier_below_policy`, and a stored tier or provider default below a floor raised since create refuses at claim with `policy_changed_since_create:tier_below_policy`. Unknown `ephemeral.*` keys now log one warning per server process naming the keys, never their values.

- Ephemeral agents (#1074): one provider-capability table now drives the `allowed_providers` rule, the create and claim provider checks, the effort mapping and the MCP tool's provider list. A create response carries `enforcement` (`hard` on Claude Code, `advisory` on Codex), and a provider that cannot run a requested tool atom refuses with `tool_unsupported_on_provider:<atom>`, which no current provider does. Accepted providers, refusals and stored files are unchanged. The label values and the new rule are provisional.

- Ephemeral agents (#801) accept an explicit `effort` and apply `ephemeral.default_effort` and `ephemeral.max_effort` (Claude Code `--effort`, Codex `model_reasoning_effort`).

- Ephemeral agents (#801) accept an explicit `model_tier` and apply `ephemeral.default_tier`, `ephemeral.max_tier` and the top-level `model_tiers` table at create, and again at claim.

- `POST /sessions` and `POST /sessions/{session_name}/terminals` accept
  `lookup_only=true` with an `idempotency_key`: the request returns the terminal
  that key already committed, without waiting for it to initialize and without
  creating anything (404 when nothing is committed, 400 without a key) (#773).
- `examples/decision-model-host`: hosts the open-weight JevK5-4B decision model behind
  a loopback-only `/v1/systemone` API. Locally, it uses llama.cpp, with Metal or the CPU.
  On AWS, a CDK stack creates a single GPU instance with no IAM resources. Its services
  bind to loopback and are reached by SSH tunnel, and it stops itself when idle. The CDK
  tests pin those properties (#952)
- Conversational workflow authoring: `cao workflow create` / `update` and the `workflow_create`,
  `workflow_update`, `workflow_get` and `workflow_validate` MCP tools (#583 Bolt 3) (#699). Spec writes
  are atomic and serialized per workflow, so two concurrent creates cannot both succeed and an update
  with a stale `--expected-hash` is rejected at commit time. Lint warnings are shown on the default CLI
  output. Every `cao workflow` HTTP verb and every workflow MCP tool forward
  `CAO_AUTH_LOCAL_TOKEN` when API authentication is enabled. The Python workflow SDK's
  run-step transport does not yet receive that credential; subprocess credential delivery
  remains a separate security-boundary decision.
- Launch records (#1082): CAO writes one content-free record per terminal launch to a new
  `launch_records` table (labels, timings, ids and the reported outcome, never prompts or output)
  and keeps it after teardown, with the reason the launch ended. `launch_status_events` records
  status changes for a provisional busy-time figure. `report_outcome` takes an optional
  `terminal_id` and returns `launch_linked`, and `POST /outcomes` takes `launch_terminal_id`: only a
  self-report or the launch's direct creator may link, and the route answers `403`, writing
  nothing, when records exist for that id and none is bound to the reporter. **Behaviour change:**
  a fresh Claude Code launch now always gets a CAO-generated `--session-id` (never together with
  `--resume`), so a Claude Code CLI too old to know the flag fails every fresh launch.

- Opt-in authored memory links create same-scope relationships on store or repair; lint reports missing and cross-scope targets, and `memory_related` explores active inbound or outbound relationships to depth two with recall visibility, hooks and metadata but no memory bodies. (#1449)
- Add deterministic CI and exploratory nightly Hypothesis profiles, with core property tests for provider status, memory isolation and workflow settlement. (#1496)
- Add flow authoring routes (`POST /flows/validate`, `PUT /flows/{name}`, and a validated `POST /flows` with an optional `enabled`), and give herdr-app terminals the `cao.profile`, `cao.caller` and `cao.waiting` labels. (#1504)
- Add the CAO window example for the Herdr app (`examples/herdr-app-cao-window`): a second Herdr window that shows only CAO sessions, schedules and workflows, with an installer and uninstaller for macOS. (#1505)
- `CAO_INSTANCE_LABEL` names a server: `GET /health` reports it as `instance_label`, and the web UI shows it beside the title and in the browser tab, so a local server and a cluster supervisor can be told apart. (#1511)

### Changed

- `examples/aidlc-portfolio`: `question answer` now requires a packet-bound, single-use
  `--approval-id` instead of `--answered-by`; removed `learning approve` / `learning reconcile`
  and `memory refresh` / `inspect` / `clean` in favor of `learning propose` / `list` /
  `promote` / `reject`, with promotion recorded against a CAO memory entry. `dispatch check`
  no longer returns memory baseline revisions, and learning proposals now record promotion
  metadata instead of `baseRevision`. CAO resolves project memory per terminal, so runners
  cannot recall the supervisor's scope: the new `dispatch message` renders the runner
  assignment with the promoted learnings that apply to it, from the supervisor's own
  `memory_recall`, and `learning promote` now requires the `--memory-key` that `memory_store`
  returned (#936).

- Opt-in non-accessing inspection for CLI memory list/show and HTTP GET
  memory views. Agent recall still reinforces access counts; repeated
  operator views cannot make lessons promotion-eligible. Part of #861.

- Opt-in `memory.lifecycle.enabled` excludes active supersedes targets from
  injection and adds transient recall labels/demotion. Defaults and canonical
  Markdown remain unchanged; score/relevance demotion is always on. Ordering
  and labels share one supersedes snapshot, including related targets. Part of #861.

- Batch lifecycle eligibility seam for native, vault, related and curator
  injection paths, with lazy checks before caps and per-source fail-open
  diagnostics. The registry contains only the built-in supersedes source,
  disabled by default; ordinary explicit recall remains unfiltered.
  Part of #861. Refs #867.

- On-demand `cao memory list --query Q --explain` compares default/relevance
  ranks without recording access or exposing memory content, tags or paths.
  Both pools share one supersedes snapshot for consistent ranks and labels;
  source failures are visible and errors omit paths and keys. `lexical_degenerate`
  reports all-zero lexical batches without changing ranking.
  Table/JSON output is bounded; `memory.explain_enabled` defaults to true and
  supports `CAO_MEMORY_EXPLAIN_ENABLED`. Part of #861.

- Opt-in memory recall `sort_by="relevance"` over the widened candidate pool,
  with all-term tiers and bounded age influence for native project rows.
  Missing, empty and whitespace-only queries follow the exact recency path,
  including source selection and access effects; defaults are unchanged. Part of #861.

- `assign` and `handoff` now launch ephemeral agents (#801) from their creator terminal: Claude Code by default, Codex when an operator allows it.
- Ephemeral agents (#801) can now be claimed and launched by their creator through the HTTP API, under a short lease, with the policy re-checked at claim and release on delete or retention cleanup. `ephemeral.enabled` stays off by default.
- Persistent agent descriptions with creation-time CLI/MCP labels and editable
  descriptions in Web UI Home and Agents (#942).
- `cao agent assign`, `handoff` and `send-message` accept `--message-file PATH` (`-` for
  stdin) in place of the positional MESSAGE, the file/stdin input #616 asked for: read as UTF-8,
  one trailing newline dropped, mutually exclusive with MESSAGE, and refused when empty.

- The publish workflow now refuses, in seconds, a release tag whose version
  `pyproject.toml`, `uv.lock` and the devcontainer feature do not carry, and a
  version the target index already serves: both TestPyPI and PyPI on a release,
  only the chosen one on a manual dispatch (`scripts/assert_release_version.py`).
  v2.5.1, v2.5.2 and v2.5.4 each spent ~80 minutes building wheels before TestPyPI
  answered `400 File already exists`, because the tag sat on a commit that had not
  been bumped. The failure text names the remedy for the situation it found.
- Security regression tests derived from the review harnesses Augusto Santos
  (@gutosantos82) wrote while assessing CAO's CI security gates: a route-by-scope
  authorization matrix with auth enabled (every HTTP route x no/read/write/admin
  token, handlers stubbed, admin-only and read-tier routes pinned as literals), a
  browser-boundary matrix for the Host (#124), WebSocket Origin (#533), CSRF
  (#605), malformed-Origin (#656) and scheme-aware same-origin (#658) guards, and
  filesystem invariants for the per-terminal FIFO path (#823) and atomic-file
  modes under a concurrent writer (#821). `test/security/`. (#938)
- Simulation-only cross-zone robot transport example (#845): existing CAO CLI
  supervisor, zone-operation, and checker agents share a persistent MuJoCo
  kinematic world through scoped MCP tools. Includes measured custody handoffs,
  operator stopping, refusal/interruption cases, alternative robot setup, and
  isolated optional dependencies; no additional reasoning framework or hardware path.
  The generated launch command carries an explicit, nonblank operator request.
- Security groundwork for ephemeral agents (#801): installed profiles whose
  names match the reserved pattern can no longer be launched or listed;
  installed-profile APIs and CLI lookups refuse those names, and cao-server
  warns about them at startup. Terminal responses include a registry-derived
  `ephemeral` boolean. Ephemeral callers cannot delegate or start workflows
  unless the operator sets `ephemeral.child_may_delegate` to `true` in
  `settings.json`. Workflow `run`/`resume`/`start` now refuse when
  `CAO_TERMINAL_ID` is set but the calling terminal cannot be resolved.
- Ephemeral profile creation (#801): `create_ephemeral_agent` and
  `POST /ephemeral-agents` are available behind `ephemeral.enabled`, off by
  default. Creation stores a pending row, two live files and an archive.
  Live files remain until collection or release; registry rows and archives are
  retained. There is no background sweep, so keep the feature disabled outside testing.
  The live files and archive can be deleted by exact path while no ephemeral
  terminal exists. Reserved names also refuse remote placement with
  `remote_placement_not_allowed`.
- Advanced CodeQL analysis for same-repository and fork pull requests, with
  Python, JavaScript/TypeScript, GitHub Actions, and Rust coverage, plus `main`,
  weekly, and manual scans. CI workflow definitions and their `CODEOWNERS`
  policy are assigned to repository maintainers; the security guidance covers
  required owner review, stale-approval dismissal, merge gates, and the
  administrator-managed cutover (#857, #858).
- terminal records keep the model each terminal was launched with (`model`)
  and whether its provider applies a launch model (`model_honored`). Each
  provider declares the second through `honors_model`; the base default is
  `False`, so a provider that has not declared it is never reported as having
  run a model. Both columns are nullable and added by migration, and rows from
  before it read as unknown. Terminal and session responses,
  `cao session status`, and the ops MCP `get_terminal_status` and
  `get_session_info` return both fields; `list_siblings` and the delegation
  tool results are unchanged (#810)
- launch-decision platform: `model.route` (`small`/`medium`/
  `large`) and `effort.route` (`low`/`medium`/`high`), each `off`, `shadow` or
  `on`, all off by default. Deciders register under the `cao.deciders`
  entry-point group; the built-in `fixed_table` looks a tier up by profile,
  then role. The top-level `model_tiers` setting maps each provider's tiers to
  model IDs. Shadow and on write content-free rows to a new `decision_records`
  table (a keyed message hash, never the task text), kept 90 days. Operators
  control it through `cao decisions`, `cao-server --decision`, the
  `CAO_DECISION_*` variables and the ops MCP decision tools; the agent-facing
  MCP server has none. Assign, handoff, elastic assign and CLI handoff that
  omit a model ask `model.route`; an explicit model always wins. In on mode
  their result notes the model that ran, carried in the optional
  `X-CAO-Decision` response header, and agent tool definitions are unchanged.
  With every point off, launches are unchanged. See `docs/decisions.md` (#810)
- `cao decisions off` turns every decision point off, including a running
  server's environment and startup-flag overrides, and waits up to the shadow
  timeout plus five seconds for in-flight external decider requests to finish;
  if they don't, it exits non-zero and the halt stays. An installed external
  decider must send only while holding `decisions.egress.egress_permit`, which
  refuses during the halt. `cao decisions enable|disable|show <name>` run the
  decider package's own consent, revoke and status commands, and `cao
  decisions status` shows the halt and each installed decider's version and
  kind without importing it. Ops MCP gains `decisions_off` and cannot grant
  consent. Core still bundles only `fixed_table` and makes no external call.
  See `docs/decisions.md` (#810)
- pane-mode windows caption each pane with the terminal running in it.
  `pane_window` gets `pane-border-status` and a border format reading the
  `@cao_terminal` mark, so the caption survives an agent whose TUI sets its own
  pane title. Set on that window only, and skipped for a window that carries a
  `pane-border-status` of its own, so an arrangement by hand is left alone. A
  tmux that refuses the options costs a warning rather than the spawn (#74)
- built-in `workflow_scout` role (`@builtin`, `fs_read`, `execute_bash`,
  `@cao-mcp-server`). The shipped scout profile previously resolved through
  the unknown-role fallback to unrestricted `["*"]`. It now resolves to this
  allowlist. `execute_bash` is still a full shell, so withholding `fs_write`
  and `web_fetch` is a category restriction, not a sandbox. (#746)
- `terminal.pane_layout` chooses how a pane-mode window is arranged after each
  spawn: `tiled` (default, unchanged behaviour), `even-vertical`,
  `even-horizontal`, or `none` to leave tmux's own splitting alone. The split
  direction follows the layout rather than being configured separately, because
  `select-layout` overrides the direction a pane was split in. Each layout holds
  a different number of agents before the window is full, and the terminal that
  does not fit still falls back to a window of its own (#74)
- `terminal.spawn_mode: "pane"` puts every terminal `assign` / `handoff` creates
  into one tmux window as a pane, re-tiled after each spawn, so a supervisor
  watches the whole fleet at once instead of cycling through a window per agent.
  The window is named by `terminal.pane_window` (default `cao-agents`) and the
  first pane terminal in a session creates it; when tmux has no room for another
  pane, that terminal falls back to a window of its own. Default is unchanged
  (`window`), and window mode addresses terminals exactly as before (#74, #73)
- **`CAO_AUTH_LOCAL_TOKEN` now works on its own** (#706). Setting it with no IdP
  configured switches the auth layer on in a local-token mode: every scope-gated
  route, the PTY WebSocket handshake and the AG-UI stream must present exactly that
  value as a bearer, compared in constant time, and anything else is refused with
  401. Previously the variable was read only when an IdP was already configured, so
  on a default install it did nothing, while the environment-variable reference
  described it as a working local bearer token. Opt-in: with none of the three auth
  variables set, behavior is unchanged. The default-unauthenticated posture is now
  spelled out in `docs/configuration.md`, along with two consequences of turning
  the mode on: the `cao` CLI and the bundled Web UI send no bearer yet, and the
  token is inherited by every agent pane's environment.

- Operator ergonomics on the HTTP API: `working_directory` on `POST /sessions`,
  `POST /sessions/{name}/terminals` and `POST /sessions/{name}/terminals:operator`
  accepts the spellings an operator pastes from a browser on WSL (quoted, `~`,
  Windows drive paths mapped to the `/mnt` interop mount); `GET /fs/dirs` lists
  server-side subdirectories for a folder picker; `POST /sessions/{name}/label`
  gives a session a display alias surfaced on the session listings; every
  handled response carries an `X-Server-Time` header, exposed through CORS, so
  a browser can correct for clock skew

- New request parameter `create_working_directory` (default `false`) on
  `POST /sessions`, `POST /sessions/{name}/terminals` and
  `POST /sessions/{name}/terminals:operator`: opt in to CREATING a missing
  `working_directory`. The default is the must-exist behaviour every caller has
  always had, so the MCP `handoff`/`assign` tools keep the fail-fast contract
  their descriptions state -- an agent's typo'd path stays a correctable error
  instead of an empty tree a worker silently starts in. The Web UI sends it
  whenever the operator typed a path. When a request opts in, the folder is
  judged under the same path policy as the MCP tools (a missing target by its
  nearest existing ancestor) and created at the point of use, after every check
  that can refuse the request, so a rejected request leaves nothing behind

- Profiles tab in the Web UI: browse, search, create (from template with live
  preview, or from scratch via a schema-driven form), edit, clone, and delete
  agent profiles over the profile management APIs, with validate-before-save
  surfacing bounded findings and the truncation-marker contract (#510)

- Ephemeral settings (#801): `ephemeral.max_tier`, `default_tier`, `max_effort`, `default_effort` and the `model_tiers` table are now validated, not ignored with a warning. A ceiling without a default, an invalid value, or a table missing a required mapping refuses every ephemeral create and claim with `policy_config_error:<key>`. Explicit `model_tier` and `effort` no longer refuse with `tier_not_supported`/`effort_not_supported`, and the 'not applied yet' notes and create warning are removed.

- A plain (non-Git) directory is now an approvable plan, keyed by its canonical path.

- Script runs execute in, and fingerprint, one project root (#699): the run request's optional
  `working_directory`, defaulting to cao-server's working directory. The CLI sends its current
  directory (or `--working-directory`) and the MCP tools send the calling terminal's directory, so
  script runs started from those clients now run in the caller's directory instead of cao-server's.
  Agent steps that name neither a working directory nor a caller default to the run's root. A project
  root outside Git is now an approvable plan instead of `plan_identity_unavailable`. Approvals granted
  for a plan fingerprinted against a different directory must be granted again.

- While approval is enforced, a script run refuses to launch further agent steps (HTTP 409,
  `kind: plan_inputs_changed`) when an agent profile or the memory-enabled setting changes after
  the admission snapshot. That snapshot is captured before the approval check (#699).

- `cao workflow get` / `update` / `delete` validate and percent-encode workflow names;
  `cao workflow validate --json` returns the `{ok: false, ...}` envelope on failure; `cao workflow
  delete` gains `--json` (#699).

- SECURITY.md now states the supported release line as 2.x (it said 1.x while
  2.5.x was on PyPI), guarded by `test/test_security_policy.py` against the
  version in `pyproject.toml`, and documents how maintainers handle a report:
  triage in the advisory draft, fix in its private fork unless the finding is
  already public, no draft advisory identifiers in public commits or PRs, CVE
  through Amazon's CNA rather than GitHub's request button, release before
  publishing with an affected/fixed statement, reporter credit, and a
  regression test for the class.
- Dependabot now watches every tracked lockfile, not only the Actions pins:
  `uv.lock` (root and the two example projects), the seven npm lockfiles, the
  TUI `Cargo.lock`, and the two `bun.lock` files, with a seven-day release
  cooldown and weekly minor/patch groups per ecosystem. The guarded `braces`
  fork is excluded so Dependabot cannot propose a registry replacement for it.

- The MCP server now requires fastmcp 3.2.0 or newer (was 2.14.0), the
  version CI tests. fastmcp 2.x does not export `ToolResult` from
  `fastmcp.tools`, so `cao-mcp-server` would not start on it. Upgrading
  CAO upgrades fastmcp (#801).

- record the originating install handle in each shared context copy's frontmatter
  (`x-cao-source-stem`), so a reinstall can tell its own prior copy apart from a
  different profile that resolves to the same OpenCode agent id. The key is
  CAO-written: a source profile that declares it at the top level of its
  frontmatter has that line replaced by CAO's own at install, and the install is
  refused when the result does not read back as the marker CAO wrote. Only the
  top-level entry is touched — a literal scalar whose text mentions the key, or
  a nested mapping key spelled the same way, is left as written — and
  frontmatter written as a single flow mapping (`{name: x, ...}`) receives the
  marker as an entry inside the braces, so valid flow-style profiles install
  (#493).

- write the shared context copy atomically, via a same-directory temporary file
  and `os.replace`, so an interrupted install cannot leave a truncated copy; a new
  copy is created `0o600` regardless of umask, and a reinstall preserves the
  existing file's mode (#493).

- `list_outcomes` clamps `limit` to 200 client-side; the service already clamped
  silently, so `limit=500` keeps working rather than becoming a 422.

- Collect pull-request changelog fragments at release time to avoid conflicts on the Unreleased section. (#1469)
- PR review runs more than one review job of each engine at a time. The repository variable `PR_REVIEW_SLOTS` sets the number, and the default is two. (#1562)

### Fixed

- The release job now promotes the hand-written `## [Unreleased]` section to the dated
  release section and inserts a fresh empty one instead of replacing the changelog with
  commit subjects through git-cliff (#1353).
- The `memory_store` and `memory_forget` MCP tools now honor the caller's local memory switch
  when a remote memory owner is configured (#1087). `memory_recall` checked the switch before
  branching to the owner, but the write and delete tools did not, so a caller with memory off
  was refused a read yet could still write or delete on the owner, which applied only its own
  switch. Both tools now return `disabled: true`, as `memory_recall` does, without calling the
  owner.
- Ephemeral profiles explicitly omit the inherited skill catalog while keeping named skill
  loading available. Every live-profile load verifies the parsed bytes against the registry
  hash and fails closed on missing or modified data, including claim-less launches and provider
  reloads. `workflow_cancel` now requires `ephemeral.child_may_delegate` for ephemeral callers;
  the guide also reflects terminal-target binding for MCP messaging, answers and deletion (#801).

- Antigravity CLI workers no longer report under another worker's terminal id.
  Every `agy` process starts every server in the shared
  `~/.gemini/config/mcp_config.json`, and each worker's entry pinned its
  `CAO_TERMINAL_ID`. So a reviewer assigned while its developer was alive also
  ran the developer's `cao-mcp-server`, and its `send_message` could reach the
  supervisor labelled with the developer's id. Entries now carry no identity:
  `cao-mcp-server` takes `CAO_TERMINAL_ID` from the `agy` process environment,
  workers with the same server config share one entry (owners listed under
  `caoTerminalIds`), and leftover per-terminal entries are removed at the next
  launch (#940).
- Script-run frozen memory now uses the memory gateway, so a configured remote memory owner
  supplies the same context as live terminals instead of freezing stale local memory. A journal
  read failure for a known script run now withholds memory with a warning instead of falling back
  to live, unfrozen memory; non-script runs keep their existing fallback. A memory resolution error
  now gives the step no memory with a warning, as on the live path, instead of failing it. This
  includes a local read error and a remote owner that is unreachable, errors, or has memory
  disabled (#828).
- Context injection with a configured remote memory owner now honours the operator's local
  memory switch. The switch was only checked on the local curated path and on the
  frozen-replay path (#828); with a remote owner configured and the switch off, a live
  terminal's first message, and the Claude Code/Codex/Kiro CLI provider-config-file memory
  plugins, still called out to the owner and injected its block. The check now sits in
  `memory_gateway.memory_context_for_terminal`, the single choke point all five callers
  (the first-message path, the frozen-replay path, and the three provider plugins) go
  through, so the owner is no longer called at all for context injection when the switch is
  off; it is unreachable, not merely unused (#1071).
- Every client call that creates a session or terminal synchronously (`cao launch` without
  `--headless`, `cao agent handoff`, the `launch_agent` app gesture and the `cao-ops`
  `launch_session` tool without a message) now sizes its wait from `provider_init_timeout`
  and the profile's override of it, through one shared derivation, instead of from
  `mcp_request_timeout` or a per-site literal (30s, 150s, 300s). A successful but slow
  provider init was being reported to the caller as a transport failure while cao-server went
  on building the worker, so a retry collided with a session that already existed. Only the
  read half of the request timeout widens; an unreachable server still reports in 5s. A guard
  test enumerates every create call site and fails on one that neither defers init nor derives
  its budget. `GET /health` now reports the server's `provider_init_timeout` so an operator can
  check that a client on another host sees the same value (#710).
- `cao agent handoff` no longer loses the worker when provider startup
  outlasts the client's create timeout. The create is retried under one
  idempotency key with the full timeout each time (sized per profile by #710),
  and cao-server holds a replay until the original initialization finishes, so
  input is sent only to a ready worker. If startup outlasts every attempt, the
  handoff fails but reports the worker's terminal ID and sends it no input; if
  the original startup failed, that cause is reported and no second worker is
  started. A keyed replay of a create whose initialization failed answers 424
  with the cause, and a keyed replay no longer publishes `post_create_session`
  again (#773).
- Inbox delivery no longer types a queued message into an open user-answer dialog (#896). With
  `CAO_EAGER_INBOX_DELIVERY=true`, a message for a Claude Code terminal sitting in
  WAITING_USER_ANSWER was pasted into the AskUserQuestion dialog, marked DELIVERED, and the
  trailing Enter answered the question. Eager delivery now holds the message while a provider
  that declares `blocks_orchestrated_input_while_waiting_user_answer` shows a dialog, and
  `dispatch_input`'s dialog guard covers every `OrchestrationType` (including `send_message`),
  not a hand-written subset. A refusal caused by an open dialog keeps the message PENDING for
  the next IDLE/COMPLETED event or reconcile sweep instead of marking it FAILED. The guard also
  covers the swallowed-Enter recovery from #78: a bare Enter submits what is already in the
  composer without going through `dispatch_input`, so it checks the same predicate itself rather
  than relying on a dialog happening to hide the composer box.
- Web UI: the three create calls in the browser client (start a session, add a terminal to a
  session, run a flow on demand) now size their budget from the server's `provider_init_timeout`
  as well, instead of the fixed 90s they carried. 90s is below a successful Antigravity init at
  stock settings, which the same change sizes at 430s, so the browser gave up and showed a
  failure while cao-server went on building the worker. The budget comes from one exported
  `createBudgetMs()` helper, which reads `provider_init_timeout` from `GET /health` once per page
  load and applies the same arithmetic as the Python helper, so both clients derive the same
  number. An unreachable server, or one old enough not to report the field, falls back to the
  previous 90s. Deadlines on reads, cancels and the profile authoring round-trips are not
  init-bound and are unchanged. A guard test enumerates the create call sites, fails on a fixed
  timeout literal or a create that bypasses the helper, and fails if a new create call is added
  without being registered; it also reads the Python constants so the two derivations cannot
  drift apart. The UI still sizes from the server's global value only, because `GET /health` does
  not report a profile-level override (#710, #1002).
- Workflow scripts over 131,072 characters (128 KiB) now fail `validate`, `create`, `update`,
  `run` and `submit` with a `syntax` finding that names the size and the limit, instead of being
  parsed. On CPython 3.10 `ast.parse` segfaults the interpreter on deeply nested source and no
  exception can catch it, so the linter and the `INPUTS` extractor each refuse oversize source
  before parsing. A script between 128 KiB and the 256 KiB spec budget that ran before this
  release must be split (#969).
- Vault scan now re-reads a note whose size, mtime or ctime changed across the read window up to
  three times with a short backoff, as ADR-006 specifies, instead of skipping it on the first
  torn read. A note saved by Obsidian during a reconcile is indexed from the clean re-read; a
  note still changing after the bound is recorded as `unstable_skipped` with the attempt count in
  the finding detail and its prior row is left intact (#644).
- Vault configuration validation no longer queries the database. `VaultConfig` validators are
  pure, so a `memory.vault` document with a project mapping validates on a fresh `CAO_HOME_DIR`
  that has never run `init_db()`, and `cao config list` shows it without a database. Project
  aliases are still canonicalised, and alias-equivalent mappings still refused, on the loading
  path (`get_vault_config`) that owns a database; a guard test keeps every vault validator free
  of `clients.database` (#644).
- `cao-server` now refuses to start when another `cao-server` already owns the
  same `CAO_HOME_DIR`, whatever port either uses. The server takes an exclusive
  `flock` on `server.lock` in the data directory before the database, recovery
  sweeps, terminal registry, status monitor or port bind, holds it for the
  process lifetime, and the second instance exits non-zero naming the owning
  PID, port and start time. Previously the port was the only guard, and a
  second server on another port silently marked the first server's in-flight
  launches as interrupted, double-delivered inbox messages on the herdr
  backend, and could tear down the first server's tmux panes. Two servers on
  one data directory are unsupported; use a separate `CAO_HOME_DIR` and
  `--port` per server (#406, #709).
- Concurrent blocking script starts with the same run id now return a conflict
  for the loser without changing the winning run's journal or live record.
- Script runs under approval enforcement now stop before spawning if their run row
  cannot be recorded. A known script run with a missing row supplies no memory
  and logs a warning, whether enforcement is on or off. Its launch guard also
  refuses fresh agent launches while approval is enforced.
- Kiro CLI agent specs installed by CAO now carry `includeMcpJson`, the name Kiro CLI documents, instead of the retired `useLegacyMcpJson` alias, which Kiro rejected as a duplicate field whenever another writer added the canonical key (#1026). The profile field keeps its `useLegacyMcpJson` spelling and is now actually forwarded into the spec; previously it was accepted and ignored.
- `cao session send` no longer prints the previous turn's answer, and no longer
  waits out its timeout on a turn that finished (#735). `POST /terminals/{id}/input`
  now returns the `dispatch_boundary` of the turn it started, and
  `GET /terminals/{id}` reports `status_generation` (the output generation the
  status was earned at) and `output_generation` (the current counter). The CLI
  refuses a status earned at or before the boundary; once output has landed
  without the status being re-earned it gives the stamp 8 s to move, then warns
  on stderr and finishes on the frame as before. A cao-server restart during the
  wait is detected and warned about instead of waiting out the timeout. Both
  fields are additive: `success` is unchanged, and an older server gets the
  previous behaviour.
- **Security:** a task's text could be executed by the worker's login shell. If `codex`
  exited during startup (for example on a network timeout while reading the account),
  its `› Error: ...` line read as an idle composer, the exit-to-shell check was switched
  off until initialization had completed, and the assigned task was pasted into bash,
  which ran every line of it including backtick and `$(...)` substitutions. Codex
  startup now reads the pane's foreground process on every readiness poll and once more
  before declaring ready, a ready verdict from a pane that is back at the shell is ERROR
  whether or not initialization has finished, and the shared delivery path re-checks the
  status and the pane's foreground process immediately before typing, for every provider
  that records a shell baseline. `assign` and `handoff` now tear down a worker whose
  provider is in ERROR or has exited to the shell by delivery time and report
  `provider_exited` (or `provider_exited_after_dispatch` when a resubmit was refused after
  the task had been typed once); previously the dead worker was kept and reported as
  waiting on a prompt (#1018).
- Corrective workflow re-prompts now reuse the attempt's rendered prompt, so
  workflow inputs and earlier step outputs stay filled in when structured output
  is missing or invalid (#966).
- `claude_code` workers running with Claude Code's `prefersReducedMotion` setting
  are no longer reported as completed while they work. That setting draws the
  spinner with a static `●`, which both status paths read as a finished response,
  so `handoff` and workflow steps tore the worker down about 2s after sending the
  task. A `●` line whose ellipsis is followed by the spinner's status in
  parentheses (a running hook, the elapsed time, the token count or `thinking`)
  is now treated as a live spinner, whatever the message before it (#908). A
  finished response that reports its own timing — `● Done. The fix is in place…
  (3m 12s)` with the end-of-turn summary under it — is the same text, so both
  detectors now look for a spinner only on the newest conversation row above the
  input box, instead of holding the worker at processing until the step timed
  out (#974). Blank rows, box chrome, the rows a wrapped chrome line continues
  onto, and the status area Claude Code draws under the spinner — the task
  list's indented checkbox rows and queued messages — are not conversation: one
  shared walker skips them on the way up, so a `⎿ Tip:` line that wrapped in a
  narrow pane, a task list or a queued message under the spinner cannot hide it
  and report a working agent as completed either. The same scope stops a
  response bullet in the bottom rows from reading as a spinner.

- `store_lesson` no longer decides the learning gate, authorizes itself, or opens
  SQLite inside the agent's process. It writes through a new `POST /lessons`
  route, finishing the boundary move #734 started for `report_outcome` and
  `list_outcomes`: an unreadable `settings.json` now surfaces as a plain error
  (503) instead of `disabled: true`, which `skills/cao-learning` tells agents to
  skip silently — so a filesystem fault used to swallow the lesson with no trace.
  A missing route or unreachable server is likewise an explicit failure, never
  `disabled`: only a 404 carrying `cao.learning_disabled` reads as the gate. The
  caller's profile and its `store_lesson` capability are now resolved on the
  server from the terminal record and profile frontmatter, so the check no longer
  depends on the agent process being able to read the profile store (#744).
- Kiro profile installation now preserves profile-defined `resources` alongside
  CAO's default context and skill resources. Reinstall existing profiles to
  include their configured resources in the generated Kiro agent configuration
  (#904).
- Copilot CLI readiness detection recognizes the downloaded-update notice prepended
  to the hint bar, avoiding initialization timeouts after a background update.
  Busy, waiting, error, and unrecognized rows still prevent readiness (#870).
- Script workflows that exit while a process they started still holds their
  stdout/stderr now settle on the script's own exit. On Python 3.11+ such a run
  used to wait out the whole wall-clock bound and be recorded as a timeout with
  its output dropped, and on 3.10 it did not settle until that process exited.
  The pipes now get the reap grace to drain, and a warning names the case (#894).
  Timeout and cancel likewise settle once the script itself is gone, instead of
  waiting for that process, and a timed-out run closes the pipes too.
- `cao launch` with an initial message no longer gives up on the first failed
  poll of the delivery state (#882). A failed poll that is not a 4xx (a
  connection error, a read timeout, a 5xx, or a reply that is not JSON) is
  retried until the init allowance runs out, so `--async` no longer exits
  non-zero for a task the server goes on to deliver. A 4xx still fails at once,
  and a timeout after failed polls says the message may already have been
  delivered.
- `cao session send`, the headless `cao launch` run, `cao worker send` and
  `cao worker attach` no longer lose the agent's reply when one status poll
  fails while they wait (#1016). The same rule as #882 applies: a connection
  error, a read timeout, a 5xx or a reply that is not JSON is retried until the
  send timeout, a 4xx fails at once, and a timeout after failed polls names the
  last error. Broker errors from `FleetClient` now keep their HTTP status, so a
  worker's 404 still fails at once.
- The EKS example image (`examples/cao-clusters/kubernetes/eks/Dockerfile`)
  ships a Wolfi runtime base (`cgr.dev/chainguard/wolfi-base`, pinned by
  digest) instead of `python:3.12-slim`, which now only builds CAO's wheel in
  a stage that does not ship. Amazon Inspector reported two critical and five high
  findings on the Debian 13 image (curl, expat, zlib, gnupg2), none with a
  fixed build in Debian; the Wolfi image scanned with none. Node and npm come
  from the distribution rather than NodeSource, so no gnupg is installed, and
  pip is current. A Debian-family `BASE_PROVIDER_IMAGE` still builds.

- Audit all tracked npm, Bun, uv, and Cargo dependency graphs in every CI run
  and weekly, including development dependencies and unfixed advisories. Block
  every HIGH/CRITICAL finding and scan error, and publish complete inventory and
  finding summaries. Replace the affected `braces` package in docs, web UI,
  and MCP Apps with the provenance-verified published guarded fork
  `@dieub/braces-depth-guard@3.0.3-pn.3`, retaining a small shared patch for
  acyclic AST parent-link bounds. Verify dev-only inventory with real Trivy,
  fail non-vacuously on missing consumers, and preserve three-project failure
  aggregation. No advisory exemptions or fabricated versions are used.
- Preserve canonical dependency identity for the guarded fork in GitHub's
  dependency graph: private one-statement local adapters retain existing
  `braces` imports while the real package remains directly visible.
  Reject and revert the npm version-2 workaround, which produced an unparsed
  alias rather than a correctly identified dependency.
- Vendor the verified guarded-fork tarball so cold installs in all three
  toolchains survive registry removal without changing package identity,
  version, license, or integrity. Document the fork's upstream-advisory blind
  spot and concrete weekly/pre-release maintainer tracking checkpoints.
- Consolidate the dependency fixes from #888-#890: update `source-map-js`
  throughout docs, web, and MCP Apps, plus docs `compression` and `proxy-addr`.
  Clear the remaining Joi, selector-parser, and Tinypool scan findings with
  upstream fixed releases and explicit overrides where older consumer ranges
  exclude them. Add source-map, selector, worker-pool, and all-copy lockfile
  regressions without changing scanner exclusions or severity policy.
- `copilot_cli` launches no longer time out after 60 seconds on Copilot CLI
  1.0.91 (#870). Copilot repaints only changed cells in its full-screen view,
  so the raw output stream never shows a settled idle prompt; the provider now
  opts into the stale-processing capture check so a quiet terminal is
  re-checked against the rendered pane, and recognises the footer rows 1.0.91
  draws below its prompt. When initialization does time out, the server log
  names the first unrecognised row below the prompt.

- A deferred initial-message redelivery could be confirmed by a repaint of the
  provider's startup completion box. `StatusMonitor.notify_input_sent` cleared
  the "IDLE reached from COMPLETED" marker on every arm, so the flap guard from
  #566 covered only the first attempt: after one swallowed Enter the full re-send
  armed again, the old COMPLETED was re-stamped past the redelivery boundary,
  and a task that never ran read as delivered. The marker now survives the arm
  (it is cleared by any stamped transition instead), so the repaint is refused
  on every attempt; the narrow pre-dispatch-eviction case this leaves
  indistinguishable fails toward one resubmission rather than a false
  confirmation (#566 follow-up)

- **`cao launch` could drop the initial task, or tear down a worker that had
  already done it.** The initial message is now delivered by the server as
  part of `POST /sessions` instead of a second request that raced provider
  startup, and the terminal reads as not-yet-completable until that delivery
  has been made and the worker has produced output for it. Confirmation is
  causal: `StatusMonitor` stamps every applied status with the output
  generation it was earned at, and a send is confirmed only by a started
  status whose own stamp is newer than the dispatch boundary sampled inside
  the send -- so neither a completion cached from provider startup, nor an
  unrelated redraw that merely advances the counter afterwards, nor a
  redelivery's own keystrokes can pass for this task starting, while a worker
  fast enough to finish before the send returns is confirmed rather than
  resubmitted to and deleted. Event-inbox backends (herdr), which have no
  output generation, are judged by a transition from the status read
  immediately before dispatch instead of being exempt. The outcome of that
  delivery is now durable: `GET /terminals/{id}` carries `initial_delivery`
  (`pending` -> `delivered`, or `failed` with a `kind` and `message`,
  including `waiting_user_answer` when the worker parked on a prompt and
  `interrupted` when cao-server restarted before confirming), and `cao launch
  --async` exits 0 only once it reads `delivered`, non-zero with the reason
  otherwise, instead of reporting success the moment the session row existed.
  The synchronous headless run waits for that verdict with an allowance
  derived from the provider's `provider_init_timeout` (profile override
  honoured) and only then starts the task's own 300s budget, so a slow but
  valid init no longer eats the task's time (#566)

- Mitigate the documentation toolchain's `braces` nesting-depth vulnerability
  with a local patch that preserves the published parser's behavior, and update
  `http-cache-semantics` to 4.3.0. Document the patch and disputed cache advisory,
  and run dependency regression checks as part of the existing site build
  without suppressing alerts or changing scan policy.

- claude_code: a streaming answer no longer reads as a finished turn. The
  newest Claude Code TUI draws no spinner while response text streams, so a
  settled mid-answer frame read COMPLETED (a `⏺` still on screen) or IDLE (every
  marker scrolled off), and `run_step` / `handoff` tore the worker down
  mid-answer. After a dispatch, both the raw-stream and rendered-screen
  detectors now require the end-of-turn summary (`✻ Worked for Ns`) as the
  newest line above the input box before reporting a ready status, with a 15 s
  fallback to the previous verdict for an end state that paints no summary.
  While a terminal is PROCESSING, the status monitor's per-poll re-derivation
  now reads Claude Code from its composited screen (the provider opts in with
  `status_recheck_uses_screen`, #907) instead of the raw rolling window, whose
  repaint fragments and size cap left no input box to anchor on. That re-check
  reuses its verdict while the output is unchanged, so the 15 s fallback lands
  at the next stale-pane re-check (#558) after the grace period (#865).

- Address five baseline CodeQL alerts without suppressions: remove filesystem
  probes from plugin source-kind inference, confine Kiro policy-file inspection
  to its canonical agent directory, replace the flagged Kimi footer and swarm
  status regex constructs, and check canonical schema-source metadata rather
  than a hostname substring in policy prose. Explicit local plugin paths,
  legacy Kiro filename mapping, and Kimi's content/chrome boundaries remain
  covered by regression cases.
- Run all four required CodeQL language jobs inside the main CI workflow,
  including full CI reruns, instead of relying on a separate PR trigger.
  Weekly and manual scans share the same maintainer-owned scan steps, with
  unchanged check names and fork permissions. Document how existing PR
  branches adopt the updated workflow (#857).
- refuse an install that would silently overwrite another profile's installed
  artifacts, instead of letting the second install clobber the first (#493).
  Two profile files can carry the same `name:`; the second used to replace the
  first's shared context copy — which the installed agent reads at runtime —
  and, for OpenCode, its agent file and `opencode.json` section. The check now
  runs for **every provider** and reads ownership from the context copy at its
  destination path rather than from profile discovery, so it holds when the
  installed copy is shadowed by a same-named file elsewhere, when its `name:`
  holds a `${VAR}` placeholder, when the directory is disabled, or when
  discovery fails. A profile that merely *could* produce the same id — a
  packaged built-in, or a local-store profile that has not been installed —
  does not block the install, since it owns no file yet; installing a profile
  whose `name:` matches one of the built-ins therefore still works, and the
  same profile still installs for any number of providers. The provider's own
  agent file (OpenCode `<id>.md`, Kiro `<name>.json`, Copilot `<name>.agent.md`)
  is probed as well, under that directory's case rules, so a context directory
  on case-sensitive storage can no longer let `Agent` silently replace an
  installed `agent` in a case-folding provider directory, and a provider file
  left behind by a hand-deleted context copy is refused rather than overwritten.
  That last rule holds for every provider's file, not only the one being
  installed for: while any provider's agent file for a name has no context
  record vouching for it, no install may create a new record for that name
  (which would otherwise let a later install for that provider replace the
  file on the strength of the new record). A provider directory whose listing
  cannot be read is refused as an I/O fault rather than treated as confirming
  the requested spelling. And an import — a local `.md` file or a URL — is
  written to the local store only after this check and the context writer's
  own checks (a symlink or directory at the context target, a provenance marker
  that does not read back, an unwritable context directory) accept it, so a
  refused import leaves the previously stored profile of that stem
  byte-identical; `--env` values are likewise persisted only after that point.
  Plugin install and uninstall, which replay `cao install` for every installed
  agent to re-materialise MCP servers, now enumerate the configured
  `agents.dirs.cao_installed` directory (and the default) instead of only the
  default, and replay each agent from the stem its provenance marker records
  rather than from its resolved name, so agents whose `name:` differs from
  their filename are refreshed instead of refused by the new check.

- the shared context copy is written to the configured installed-profile
  directory (`agents.dirs.cao_installed`), the directory profile discovery, the
  collision guard and the Copilot skill-injection probe read, instead of always
  the default path; a `~`, trailing-slash or symlinked spelling of the default
  still counts as the default, and with the default setting nothing moves. A
  blank or relative value under `agents.dirs` — for `cao_installed` or any
  other key — is ignored with a warning wherever CAO opens directories (profile
  discovery, the lookup behind `cao install <name>`, memory promotion's profile
  lookup, the context-copy writer),
  rather than making the server's working directory a profile source or the
  write root; the Settings API still reports the value as saved. With an
  override configured, the guard and the probe also consult the default
  directory, so ownership records written there by earlier releases stay in
  force (#493).

- **In-band provider refusals are now workflow step failures.** A provider
  that exits cleanly after printing an error is classified as `provider_error`
  instead of returning the refusal as a successful answer; `/terminals/run-step`
  maps it to 502, and the structured kind survives journal settlement and status
  rendering. (#638)

- **Workflow script run-step refusals now retain their typed reason in run
  records.** When a structured HTTP error includes a string `detail.kind`,
  `ShimHTTPError` includes that kind and its optional message in the exception
  text, so replay divergence, decision-required halts, worker errors, and
  timeouts remain distinguishable after an uncaught exception reaches the
  script's stderr tail. Unstructured responses keep the previous message.
  (#830)
- **Kiro CLI 2.25.0 turns never reached COMPLETED.** 2.25 prints the
  completion marker as `▸ Credits: turn 0.20 • session 0.20 | Time: 29s`; the
  detector wanted a number straight after `Credits:`, so every finished turn
  fell through to the separator fallback, which the new "Trust All Tools
  active" band defeats as well. A terminal reported PROCESSING for the whole
  task and then IDLE forever while the pane showed the finished response, so a
  supervisor never saw its worker complete and the Kiro e2e cases timed out.
  The marker now accepts a word between `Credits:` and the number; fixtures cut
  from live 2.25.0 frames pin idle, working and finished. The 2.25 reply
  extractor also anchors extraction to the turn's Credits lines and starts at
  the bullet-prefixed assistant row, so the startup banner, echoed prompt and
  `Trust All Tools` footer are no longer returned as the answer (#832, #837)

- **The `cao` CLI and the bundled Web UI can now talk to an auth-enabled
  server.** Neither presented a bearer, so with an IdP or a standalone
  `CAO_AUTH_LOCAL_TOKEN` configured every `cao launch`/`session`/`terminal`/
  `workflow`/`info`/`shutdown` call and every Web UI request got a bare `401`.
  The CLI's HTTP calls (36 sites across the six commands and the polling
  helpers in `utils/terminal`) now go through `utils/api_http`, which attaches
  `CAO_AUTH_LOCAL_TOKEN` from the CLI's environment to requests aimed at this
  node's API and to nothing else, and turns a `401` with no token configured
  into an error naming the variable. The Web UI takes a token from the URL
  fragment (`/#token=…`, moved into `sessionStorage` and stripped from the
  address bar before anything renders) or from a new **Server Access Token**
  field in Settings, and sends it as `Authorization: Bearer` on every request,
  `?token=` on the terminal WebSocket and `?access_token=` on the workflow event
  stream. With no token set every client sends exactly what it did before
  (#838, closes #807)

- **OpenCode agents whose display name contains spaces never reported COMPLETED.**
  The completion marker read the agent name as one `\S+` token, so a marker such
  as `▣  Sisyphus - Ultraworker · Big Pickle · 3.1s` never matched and every
  handoff to that agent ran out its timeout. The name now runs to the first `·`
  on the same line. It stops at a newline so that a reply line starting with `▣`
  cannot begin a match and cut the lines before it out of the extracted reply
  (#806, #816)

- **a custom role in `settings.json` now outranks the built-in role of the same
  name.** The resolver consulted the built-ins first, so when CAO shipped a
  built-in `workflow_scout` an operator's saved `workflow_scout` policy was
  silently replaced by the built-in's list: resolution and delegated child policy
  gained `execute_bash` and lost the listing or web-fetch tools the saved policy
  granted, while `settings.json` read back unchanged. Settings roles are now
  consulted first for every name, so a saved `supervisor`, `developer` or
  `reviewer` also takes effect where it was previously ignored. A settings role
  that shadows a built-in is logged by name (never its contents). (#746)
- **a PTY WebSocket handshake with no peer address skipped the client-IP allowlist.**
  `/terminals/{id}/ws` checked `client_host not in WS_ALLOWED_CLIENTS` only when a
  peer address was present, so a `None` peer passed instead of failing closed. Not
  reachable on a default install: the pinned uvicorn populates the peer for every
  TCP connection and its proxy-headers middleware never rewrites it to `None`, so
  this guards against other ASGI servers or middleware that leave the peer unset.
  An unattributable peer is now refused with 4003 unless the explicit `*` opt-out
  is set.

- **The terminal WebSocket's `?token=` query parameter reached uvicorn's logs
  in clear.** Two gaps: the redaction filter only knew `access_token` and
  `ticket`, and it was attached only to `uvicorn.access`, while uvicorn writes
  the WebSocket handshake line (`"WebSocket /terminals/<id>/ws?token=…"
  [accepted]`, and the `403` variant) on `uvicorn.error`, which a filter on a
  sibling logger never sees. With authentication enabled every web-viewer
  attach therefore wrote the `cao:write`-scoped JWT to stderr. `token` is now
  redacted and the filter is attached to both loggers. The filter also decodes
  percent-encoded parameter names before deciding: the server accepts
  `?%61ccess_token=<JWT>` exactly like `?access_token=`, and uvicorn logs the
  raw bytes.
- **Six read routes lacked the `cao:read` gate their siblings carry:**
  `GET /agents/profiles/search`, `GET /agents/providers` (which provider
  binaries exist on the host), `GET /sessions/{name}/terminals`,
  `GET /terminals/{id}/working-directory`, `GET /settings/skill-dirs` and
  `GET /settings/memory`. With authentication enabled they answered without a
  token. No change with authentication off (the default). The read-gating
  structural test now covers them; the only GETs left open are `/health`, the
  OAuth discovery document, the static profile schema/template metadata and the
  AG-UI stream, which carries its own credential.

- **`@builtin` in an `allowedTools` list enabled `bash`, `edit` and `write` on
  OpenCode.** The OpenCode permission translator expanded the selector into the
  four standard categories, while `utils/tool_mapping.py` treats every
  `@`-prefixed entry as a non-grant for the providers it translates. The shipped
  `reviewer` role lists `@builtin`, so an OpenCode reviewer was not read-only.
  The selector now grants nothing on OpenCode either; run `cao install` again
  for existing OpenCode agents, since the `permission:` block is written at
  install time. A profile whose `allowedTools` listed **only** `@builtin`
  previously got `read`/`grep`/`glob` (and the write and bash tools) on
  OpenCode and now gets none of them: add `fs_read`, `fs_list` and the rest
  explicitly, as the shipped roles already do (#824)

- **Codex startup handling could stall a launch, or press keys into the wrong
  dialog.** `startup_prompt_handler_timeout` is now the idle gap between
  startup prompts, with `provider_init_timeout` as the hard cap, so lowering
  the gap for another provider no longer truncates Codex's handler; the
  first-run sign-in menu is recognised as a settled state instead of running
  the handler to its cap; the handler now decides once per frame which startup
  block is actually live at the bottom of the pane and sends a key only to
  that block, so stale trust text left in scrollback can no longer answer a
  live update dialog or sign-in menu; a frame in which a further dialog is
  still being drawn is held rather than keyed, whether or not a complete
  dialog is on screen above it; the idle gap is judged on a freshly read frame
  with no dialog on it, not on the clock alone; the idle composer takes part in
  that same positional decision and status detection uses the same resolver, so
  trust wording a dismissed dialog leaves above the live composer no longer
  reports `WAITING_USER_ANSWER` and a modal arriving below a stale composer no
  longer reads as ready; initialisation fails, instead of succeeding through
  the login menu's `WAITING_USER_ANSWER` path, when a trust or update dialog is
  still on screen at the handler's cap or after the readiness wait; a
  profile's own `provider_init_timeout` now governs every Codex initialisation
  wait; the resolver's mid-redraw ("transitional") reading is honoured only
  until initialisation is over, so assistant prose quoting a startup phrase
  mid-turn no longer flips a processing terminal to `WAITING_USER_ANSWER` on
  the runtime status path; and the post-readiness check re-reads a mid-redraw
  frame a few times instead of failing an otherwise-valid login start on a
  single capture (#731)

- **`GET /fs/dirs` froze the whole server while it listed a folder (#724).**
  The handler ran its `realpath`, `exists`, `is_dir`, `iterdir` and per-entry
  `stat` calls inline on the event loop, so a large directory on a slow mount
  (a WSL `/mnt/c` path, an NFS or SMB mount) stalled every other request for
  the duration -- `/health`, the SSE streams, and the MCP calls of running
  agents. Measured at 7.6s for `C:\Windows\System32`, with a concurrent
  `/health` waiting 7.3s. The listing now runs on a worker thread; no response
  changed.

- **a new session could show an old session's display label (#724).** Labels
  are keyed by session name and outlive the server, but only `DELETE
  /sessions/{name}` and an explicit empty-label `POST` removed one. A session
  that ended any other way -- its last terminal deleted, a flow run recycling
  it, the herdr reconcile, a tmux or host restart -- left its label behind for
  the next session created with that name. Creating a session now clears any
  stale label for the name, alongside the stale forwarded-env mapping it
  already cleared.

- **a session label that fit was refused for being too long (#724).** `POST
  /sessions/{name}/label` measured its 60-character cap on the raw request body
  while storing the trimmed value, so a 58-character label pasted with
  surrounding spaces was a `422`. The cap is now measured after trimming.

- **a settings write over an unreadable `settings.json` deleted every other
  setting (#737, fixed in #997).** Each writer loaded the file leniently, so one
  that existed but did not parse loaded as `{}`, and the write then persisted
  that empty fallback with only the section being written. The `settings_service`
  writers (`POST /settings/*`, the session label endpoint) and the
  `config_service` writers behind `cao config set` now share one locked,
  atomically published read-modify-write that refuses to run when the file is
  present but cannot be read or parsed (`500` over HTTP, file untouched); two
  concurrent writers can no longer lose each other's update either.

- **enabling `CAO_MEMORY_API_URL` rejected memory keys that work without it.**
  The `/internal/memory/store` and `/forget` routes validated the wire `key` as
  the strict `MemoryKey` (`^[a-z0-9-]{1,60}$`), while the MCP tools have always
  let `MemoryService._sanitize_key` normalise it — so `memory_store(key="Prefer
  Pytest")` stored `preferpytest` in-process and 422'd through the gateway.

- **an unreadable `settings.json` reported itself as "self-learning is
  disabled".** `settings_service._load()` gated on `Path.exists()`, which returns
  False on a `PermissionError` from the parent directory — silently, with no log
  line — and swallowed every other read error, so a filesystem fault resolved to
  a configuration message. Learning still fails closed, but `/outcomes` now
  answers 503 when the file cannot be read, `GET /settings/memory` reports
  `settings_readable`, and the tools surface it as a plain `error` rather than a
  `disabled` payload that `skills/cao-learning` instructs agents to skip silently.

- **`report_outcome` and `list_outcomes` opened SQLite in the agent's own
  process**, so they failed for any agent that does not share a filesystem with
  cao-server — and unlike the memory tools they have no `CAO_MEMORY_API_URL` path,
  so configuration could not work around it. Both now call the existing
  `POST`/`GET /outcomes` routes.

- **the MCP server's terminal lookup did not carry the internal bearer token.**
  `GET /terminals/{id}` is scope-gated, so with auth enabled it 401'd, the
  terminal context resolved to `None`, and memory scope silently collapsed to
  global. A transport or auth failure now propagates instead of being reported as
  a missing terminal identity.

- **built-in memory plugins created the server's database directory inside every
  agent process.** They are discovered through `cao.plugins` entry points and that
  discovery runs at MCP-server import, so their module-level `clients.database`
  import executed its import-time `DB_DIR.mkdir()` in agents — and failed outright
  wherever the data dir is unreadable. The import is now lazy.

- **Grok's launch line inlined the whole `--rules` text ahead of the
  permission flags.** A profile plus skill catalog of several KB pushed the
  line past the tty's 4096-byte limit. The cut landed inside the quoted text,
  so the shell hung on an unclosed quote and Grok never started (an init
  timeout, not an unrestricted run), but the `--permission-mode`/`--allow`/
  `--deny` flags were the part of the line behind the text. The rules now live
  in a 0600 `rules.md` inside the terminal's private `GROK_HOME`, referenced
  from the line with `"$(cat …)"` (as the Codex provider already does for its
  instructions), the line no longer grows with the profile, and the permission
  flags precede it (#824)

- **The launch confirmation showed a Blocked list on providers that cannot
  enforce one.** `cao launch` printed `Allowed:`/`Blocked:` for every provider
  and `--auto-approve` said restrictions were "still enforced", while Hermes
  (`--yolo --accept-hooks`) and Cursor CLI (`--force`) apply no restriction at
  all and were missing from the server's soft-enforcement set, so a restricted
  supervisor on them ran unrestricted with nothing telling the operator. One
  table (`utils/enforcement.py`) now classifies every provider as native,
  prompt-only or none; the confirmation prints an `Enforcement:` line and a
  warning on prompt-only and none providers, the empty deny list on untranslated
  providers no longer reads as `(none)`, the server warning covers Hermes and
  Cursor, and a test keeps the SECURITY.md and docs tables equal to the code
  (SECURITY.md gains the seven missing rows, the docs table gains OMP). Kiro
  CLI, the default provider, moves from "Hard" to "None": it is launched with
  `--trust-all-tools` on every profile, and the `allowedTools` CAO writes into
  the agent JSON only suppresses approval prompts in Kiro; `tools` decides
  availability and is `["*"]` unless the profile sets it. Applying the CAO
  policy to Kiro at launch, and refusing restricted roles on providers that
  cannot enforce them, are separate decisions. OpenCode is the one native provider whose policy is the INSTALLED agent's: the gate now says `native at install time` and that launch overrides do not change it, instead of `Blocked: (none)` beside a native promise; the third copy of the "providers with native tool denial" list (docs/cursor-cli.md) and the prompt-only provider prose in docs/tool-restrictions.md now agree with the table, and the Kiro e2e case that asserted blocking now asserts the opposite directly (a restricted Kiro supervisor can run bash), so an environmental failure cannot pass as the expected result; on the author's machine the case has not yet produced a result (kiro-cli 2.24.1 timed out waiting for its agent prompt), so the classification rests on the launch flags and Kiro's documentation, not on an observed run (#824)
- **The local API bearer was sent to other nodes.** `handoff`/`assign` with a
  `target_host`, `delete_terminal` with a `target_host`, `get_handoff_result`
  with a `target_host`, and a remote worker's `send_message` back to its
  supervisor's `CAO_CALLBACK_URL` all attached
  `CAO_AUTH_LOCAL_TOKEN` to requests aimed at another host. The token now goes
  only to this node's own `API_BASE_URL`; cross-node requests carry no
  `Authorization` header (the elastic worker gateway headers are unaffected).
  No change when authentication is off. Behaviour change when it is on: a
  multi-node deployment that gave every node the same `CAO_AUTH_LOCAL_TOKEN`
  was authenticating these cross-node calls by accident, and they now fail
  with 401 on the remote node; the token is documented as this node's
  loopback credential only (#822)

- **Both MCP servers now pin `transport="stdio"`.** FastMCP otherwise honours
  `FASTMCP_TRANSPORT` from the environment, and an `http` value would have
  turned a stdio tool into a loopback listener with no MCP-level auth in front
  of its API hop (#822)
- **The credential gate on federated memory writes and `--redact` exports
  missed common key formats.** It now recognises Anthropic and OpenAI API
  keys, GitHub fine-grained and OAuth/app tokens, Slack tokens, JSON Web
  Tokens, Slack bot/user/app-level (`xapp-`) tokens and AWS secret access
  keys (next to an `aws ... secret`/`access` context word or a
  `SecretAccessKey` key), and it no longer lets an invisible character inside
  a prefix hide a credential: the whole Unicode format category (zero-width
  characters, bidi marks, soft hyphen, invisible operators; frozen at Unicode
  16.0 so Python 3.10 and 3.11, whose own tables are older, catch the same
  code points) plus the variation selectors, not a short list. Parsed
  documents keep their key
  context: the execution manifest and step output redact a 40-character value
  under a `SecretAccessKey`-style key, a value whose key makes the pair read
  as a credential assignment (`{"password": …}`, `{"api_key": …}`), and the
  `value` of a `{name: AWS_SECRET_ACCESS_KEY, value: …}` entry, none of which
  the text pattern can see once key and value are scanned apart. The graph export gate
  scans the parsed view (`scan_json_for_secrets`) rather than its
  `json.dumps` form, whose default `ensure_ascii` had turned a hidden
  character into a `\u` escape before the gate could strip it.
  Vendor patterns are matched before the generic `bearer`/`secret` ones, so
  the reported pattern name is the specific one (#821)

- **Atomic file writes read the process umask by setting it to 0.** The
  writer behind profile and archive updates (`utils/atomic_file`) and the
  vault writer behind federated memory notes (`services/vault/writer`) both
  derived a new file's mode with `os.umask(0)` followed by a restore. The
  umask is process-wide and cao-server is threaded, so a file created with
  the default mode by any other thread inside that window could be born
  world-writable. A new file's temp is now created with `O_EXCL` and mode
  0666 so the kernel applies the umask itself; an existing file's mode is
  preserved as before, and the umask is never touched (#821)

- **The blocked-path list for working directories and archive targets was
  exact-match only.** `/etc/passwd` passed with `allow_file`, and an existing
  directory such as `/etc/ssl` was a valid working directory. System
  configuration, kernel and device pseudo-filesystems, boot files, the
  system binary and library directories and the crontab spool (`/etc`,
  `/proc`, `/sys`, `/dev`, `/boot`, `/bin`, `/sbin`, `/usr/bin`, `/usr/sbin`,
  `/lib`, `/lib64`, `/usr/lib`, `/usr/lib64`, `/root`, `/var/spool/cron`, and
  `/private/etc` on macOS; the `/usr/lib*` entries are what makes the `/lib`
  rule hold on usr-merged Linux, where `/lib` resolves to `/usr/lib`) are now refused at any
  depth, with `/dev/shm` carved out. `/tmp`, `/var`, `/home`-style roots stay
  exact-only because projects legitimately live beneath them; a cao-server
  that runs as root must keep its projects outside `/root` (#821)
- **CI referenced GitHub Actions by mutable tag**, including in the jobs that
  hold `RELEASE_DEPLOY_KEY`, `CODECOV_TOKEN` and the Pages OIDC token; five
  steps ran `npm install` rather than `npm ci` against committed lockfiles, and
  no `uv` command was held to the committed lock: a PR that changed
  `pyproject.toml` without updating `uv.lock` had `uv run` re-resolve and
  install the new dependencies. All 66 tag references across `ci.yml`,
  `release.yml`, `gh-pages.yml`, `secret-scan.yml` and the four provider test
  workflows are pinned to the commit each tag resolved to (tag kept as a
  comment), `npm ci` is used throughout, every workflow that runs `uv` sets
  `UV_LOCKED=1` so `uv sync`, `uv run` (including inside `make`) and
  `uv export` fail on a stale lock instead of re-resolving, and the `uv sync`
  and `uv export` commands spell `--locked` as well (`publish-to-pypi.yml`
  gains the same). `.github/dependabot.yml` now exists so the SHA pins move;
  a test asserts every `uses:` is a full SHA and every uv workflow carries the
  lock policy. `cargo-deny.yml`'s actions were already pinned (#820)

- **Forwarded session environment accepted loader, shell and interpreter
  startup variables.** `--env`, the ops-MCP `launch_session` tool and
  `POST /sessions` now refuse `LD_*`, `DYLD_*`, `GCONV_PATH`, `PATH`, `HOME`,
  `SHELL`, `BASH_ENV`, `ENV`, `ZDOTDIR`, `PROMPT_COMMAND`, `PS0`, `PS1`, `PS2`,
  `PS4`, `PYTHONSTARTUP`, `PYTHONPATH`, `PYTHONHOME`, `PERL5OPT`, `PERL5LIB`,
  `NODE_OPTIONS`, `RUBYOPT` and `RUBYLIB`, whose value decides what runs as the
  operator the moment the pane starts, plus their siblings `PYTHONUSERBASE`,
  `PERLLIB` and `NODE_PATH`, and `AWS_CONFIG_FILE` / `AWS_SHARED_CREDENTIALS_FILE`,
  which the AWS SDK reads when the provider CLI authenticates at startup and
  whose `credential_process` runs the command the file names. `POST /sessions` also applies the existing forwarded-env rules at
  the HTTP boundary (422 naming the key) instead of dropping violating keys
  server-side with only a log warning (#823)

- **The per-terminal output FIFO accepted whatever sat at its path.** The
  reader checked `exists()` then called `mkfifo`, and opened the path following
  symlinks, so a same-user process that planted a symlink or regular file at
  the predictable `<CAO_HOME_DIR>/fifos/<terminal>.fifo` (by default under
  `~/.aws/cli-agent-orchestrator`) could redirect the output stream. The FIFO is now created exclusively with mode 0600, an existing
  non-FIFO at the path fails terminal creation instead of being used, and both
  opens use `O_NOFOLLOW` and verify the descriptor is a FIFO. The write end
  had the same gap from the other side: `pipe-pane -o "cat >> <path>"` follows
  a symlink and appends to a regular file, so a swapped path received the
  pane's output while the hardened reader stayed on the old pipe. tmux now
  runs `utils/fifo_writer.py` (standard library only, started by file path with `-I -S`)
  instead of `cat`, which opens with `O_NOFOLLOW`, checks the descriptor is a
  FIFO, and only then copies the pane's output into it (#823)

- **Session teardown could reach tmux sessions CAO did not create.** CAO
  shares the operator's default tmux server and names every session it creates
  `cao-<name>`, but `DELETE /sessions/{name}` (and so `cao shutdown --session`
  and the ops `shutdown_session` tool) passed any valid name straight to the
  kill, so a request for `dev` destroyed a personal session called `dev`. A
  bare name is now canonicalised to `cao-<name>` on the route, the same rule
  `POST /sessions` applies, and `session_service.delete_session`,
  `TmuxClient.kill_session` and `TmuxClient.kill_window` refuse any name
  without the prefix. Behaviour change: a shutdown request for an unprefixed
  name now targets the CAO session of that name and can no longer remove a
  personal one. A dedicated tmux socket is tracked separately (#823)

- **A failed herdr command put its raw stderr into the error returned to API
  clients.** herdr's stderr can name local paths, socket locations and flags.
  The exception now carries the redacted command and exit status only; stderr
  goes to the cao-server log (#823)

- **A failed terminal create could kill a newer session of the same name.**
  When provider initialisation failed after the session and its registry row
  were committed, the rollback killed the tmux session by name without the
  lifecycle lock, so a teardown and recreate of that name landing in between
  lost the new session. The rollback now reacquires the lock and proceeds only
  if this create's own registry row still names the session; otherwise the
  name belongs to someone else and the backend session is left alone. The
  same check now guards the compensator for a create whose caller was
  cancelled after the row committed, which killed by name too. Both rollbacks
  run off the event loop: they block on the lifecycle lock, and a same-name
  teardown holding it would otherwise have stalled every API request until it
  finished. The failure handler's whole cleanup (reader, status buffer, backend
  session or window, provider, registry row, worktree) is now one operation
  that a cancellation of the create request cannot interrupt: a cancel landing
  while the rollback waited for the lock used to unwind the handler after the
  backend kill but before the provider and row were removed, leaving a
  registered provider and a row for a terminal that no longer existed; the
  cancellation is still raised to the caller, once the cleanup is durable. The
  cleanup thread is driven by an executor future rather than a task, so a
  whole-server shutdown that lands while the rollback waits for the lock
  cancels only the waiting request and returns once the thread finishes,
  instead of spinning on a cancelled task and never exiting (#823)

- Inbox delivery now claims a message with a compare-and-set (`UPDATE ... WHERE id = ? AND status = 'pending'`) before sending it, so two deliveries that do not share a lock cannot both send the same row; this is defence in depth, since no supported setup is known to do so (#406, #709). (#1497)
- Release wheels and the sdist ship the `ui://cao/*` MCP App views again, and the demo recorder uses a free port instead of the cao-server port (#1509).
- AG-UI reports `claude-code:permission_request` instead of `claude-code:unknown_prompt` for Claude Code permission prompts read from the raw output stream, where Ink draws word gaps as cursor moves (#1512). (#1515)
- Correct the telemetry setup guidance, clarify the proposed remote commands, and show the Git upgrade command in the docs site's `cao update` example. (#1518)
- When `cao update` stops on a version-pinned install, the command it prints now uses the form uv needs for editable and git packages, and a recorded wheel or directory that is gone is named instead of failing inside uv (#1260). (#1534)
- Fix Codex elastic workers failing to report results and release their leases because the bundled MCP server missed the worker environment. (#1542)
- Recover swallowed inbox submits in Antigravity CLI sessions when the draft is still visible. (#1546)
- A script workflow step now records its terminal on its journal row, so `GET /workflows/runs/{run_id}` and the step's `/screen` and `/transcript` routes find it. When the orphan sweep finds no live run record, it closes such a terminal only if the backend proves that the terminal's own object is still live. On herdr this proof does not work yet (#1565), so the sweep closes nothing there. A `skip` decision now replays a failed step whose attempt failed before its terminal existed: the run-step response gives `terminal_id: null` and `StepHandle.terminal_id` is `None`. Before, the route returned 500. (#1558)
- Apply trailing-slash vault exclusions to matching directories and their contents while preserving literal directory names. (#1568)
- The CAO window example installs on Herdr app 0.1.20, whose new `main` layout made `install.sh` stop with exit 5, and its launcher rebuilds `CAO.app` when Herdr's updater has replaced the copy with a stock Herdr bundle. (#1595)

### Security

- **`cao-ops-mcp-server` is gated on the caller's `tools:` allowlist** (#1062). #972 gated every
  `cao-mcp-server` tool on that allowlist and recorded the operations control plane as knowingly
  ungated. The gap: `CAO_TERMINAL_ID` is forwarded into **every** server in a profile's
  `mcpServers` map, so a bound terminal whose profile listed `cao-ops-mcp-server` reached all
  18 ops tools — `launch_session`, `install_profile`, `shutdown_session`, `send_session_message`,
  the session/terminal readers and the seven `decisions_*` controls — with its allowlist
  unconsulted, and could lift an operator's `cao decisions off` by setting a point back to `shadow`
  or `on`. Every ops tool now requires the new `@cao-ops-mcp-server` grant (or `*`, or a glob
  covering it), which `@cao-mcp-server` does **not** imply. Two deliberate carve-outs:
  `decisions_off` stays reachable without the grant, because an argument-free off-only kill switch
  that needs a grant is not a fail-safe; and lifting a halt is refused for any bound terminal even
  *with* the grant, so it takes an operator context — `cao decisions set` on the CLI, or an MCP host
  running the operations server with no `CAO_TERMINAL_ID`. That refusal is enforced inside the
  mutation: `set_point` takes the exclusive egress lock, re-reads the halt marker under it, refuses a
  bound caller before writing anything, and removes the marker only if it observed it under that
  lock — so a halt an operator publishes beside a call in flight survives. `decisions_off` does
  **not** wait for that lock to publish its marker (the shared side is held for the whole of an
  outstanding decision request, and a kill switch that waits on one is not a kill switch), which is
  exactly why the removal is conditional rather than the publication locked. An operator setter that
  finds the lock busy proceeds with a logged warning, because the CLI must not lose the only way to
  lift a halt; a bound caller is refused instead. The middleware refuses early
  only to say so sooner. An operator MCP host, with
  no `CAO_TERMINAL_ID`, is unchanged on both counts. A caller that claims an identity CAO cannot
  resolve — including an explicitly empty `CAO_TERMINAL_ID` — is refused rather than treated as an
  operator, and a `CAO_TERMINAL_ID` that a profile or an agent plugin declares in a server's `env`
  is no longer written into a provider's MCP configuration. The providers that write it at launch
  inject the launching terminal's own id, overriding (and logging) a pinned one. Three have no id
  to inject and drop
  (and log) a pinned one instead, so the server takes the id of the terminal that launches it:
  antigravity, because its config file is shared across that terminal's siblings (#940), and Kiro
  CLI and OpenCode, because `cao install` writes theirs (`~/.kiro/agents/<agent>.json`,
  `opencode.json`) before any terminal exists. Those two carried a pinned value verbatim until
  review of this change; a file installed earlier keeps it until the next `cao install` of that
  agent. A bound terminal that pulls the `decisions_off` kill switch is now named in a WARNING on
  the operations server's log, since the call needs no grant and only an operator can undo it. The
  launching CAO's coordinates (`CAO_API_HOST`/`CAO_API_PORT`/`CAO_HOME_DIR`, #1075/#1089) are now
  gated on the same shape predicate as the identity: both are injected only into an entry that
  launches the bundled server (bare script, absolute path, `.exe`, module entrypoint, or the script
  named in a `uvx` entry's args), the entry's name in `mcpServers` is no longer trusted for either,
  and an entry merely named `cao-mcp-server` that launches something else gains nothing and is
  logged. The gate is #972's own middleware, moved to `security/mcp_tool_gate.py` and installed on
  both surfaces, and the `@server` spelling rule is now
  `tool_mapping.mcp_reference_covers` — the same matcher the provider layer uses — so a documented
  glob grant such as `@cao-*` authorizes here what it already authorized there.
  **How this slipped through:** the surface was recorded as ungated on purpose. #972's own guard
  declared it in `UNGATED_SURFACES` with the reason and the shape of the risk written out, and the
  suite stayed green because the declaration was the assertion. The follow-up had no owner and no
  issue until #1062. `UNGATED_SURFACES` is now empty, and both surfaces are enumerated by
  introspection in the per-tool coverage test, so a new ops tool is gated by default rather than by
  someone remembering.
  **Who holds the grant.** The #772 rule is unchanged: a profile with no explicit `allowedTools:`
  (and no `--allowed-tools` at launch) still gets `@<server>` appended for each server it declares,
  so a role-default profile (developer, `supervisor`, `reviewer`) that declares the server under the
  key `cao-ops-mcp-server` holds the grant and reaches every ops tool, short of lifting a halt. Only
  an explicit `allowedTools:` withholds it (the Kiro `tools:` field does not); to declare the server
  and withhold the control plane, pin `allowedTools:` without the grant. The gate reads the fixed
  selector, not the key the server is declared under.
  **Migration:** inside a CAO terminal, (1) a profile that lists `cao-ops-mcp-server` in
  `mcpServers` and pins an explicit `allowedTools:` must add `@cao-ops-mcp-server` to it; (2) a
  profile that reaches the server under **another key** must name `@cao-ops-mcp-server` as well.
  This includes the operator agent-plugin delivered through `cao install`, whose server key is
  `cao-ops`: `allowedTools: [..., "@cao-ops"]` becomes `[..., "@cao-ops", "@cao-ops-mcp-server"]`,
  and `@cao-ops` alone is now refused on every tool except `decisions_off`
  (`docs/agent-plugins.md`). A role-default profile that declares the server itself under another
  key is refused the same way, because the entry appended for it is `@<that key>`. (3) Review
  any profile that lists both servers and already grants a glob: `@cao-*` and `@*` cover
  `@cao-ops-mcp-server`, so such a profile holds the control plane as well as delegation, not
  delegation alone. Name `@cao-mcp-server` instead of the glob to withhold it. Profiles
  granting `*`, and operator MCP hosts outside CAO (no `CAO_TERMINAL_ID`, which is how a client runs
  the agent plugin itself), need no change.

- **Vault `secret_gate: "warn"` no longer forwards raw secret matches to a model** (#644 AC10).
  Under `warn` a secret-bearing note is still indexed and recallable, but every match is replaced by
  `[REDACTED:<pattern_name>]` at the single vault read chokepoint, so automatic injection, explicit
  recall, related-key expansion and BM25 ranking all see the marker, never the bytes. Raw bytes pass
  only when the note's frontmatter carries a per-finding acceptance bound to the pattern name and the
  SHA-256 of the matched span (`cao.secret_ok: [{pattern, sha256}]`); a boolean or pattern-only entry
  quarantines the note. `cao memory vault scan --fingerprints` prints the values an acceptance needs;
  `cao memory vault status` reports honoured acceptances (`secret_acceptances`, `secret_accepted`) and
  inert ones (`secret_acceptance_unmatched`). Fingerprints come from one acceptance-free pass, so
  they never change with what is accepted; a credential two patterns match, such as
  `NAME_TOKEN=value`, prints two fingerprints and needs both accepted before the value is served
  raw. The config-load warning for `warn` with `inject: true` is retired because the pairing no
  longer carries exposure. Redaction runs over the body exactly as the scan read it, leading
  `# Heading` included, and the heading is dropped only afterwards for display; because
  `bearer_token` and `secret_assignment` match across a line break, a heading ending in a key word
  with the value beneath it is one match, and where the marker replaces that line break the rest of
  the value's line goes with the heading, so recall can show less of the note than it holds.
  `reject` is unchanged.
  **Migration:** operators who relied on `warn` passing raw bytes to agents must add a per-finding
  acceptance to each note for each span they want served raw; until then those spans are redacted.

- **Child allowlists are bounded by the creator's delegation ceiling.** A
  terminal's `allowedTools` limited what it could call, not what it could
  create: a restricted agent could `assign` or `handoff` to a profile holding
  tools it lacked (for example a read-only reviewer launching a developer with
  `execute_bash`), and the in-session create endpoint stored whatever
  `allowed_tools` string the client sent. `create_terminal` now refuses a child
  whose resolved tools exceed the creator's **delegation ceiling**, recorded on
  the new `terminals.delegate_tools` column at creation (migration runs at
  server start), read from the creator's stored row, and never re-derived from
  a profile, so an intermediate `role: supervisor` profile cannot widen a
  restricted tree. One comparator (`utils/delegation.py`) serves installed
  profiles and the ephemeral path, which already enforced the rule.
  - **Where it is enforced.** Every creation path: `assign`/`handoff` (the MCP
    layer prechecks and the server re-checks), `POST /sessions/{name}/terminals`
    with a client `allowed_tools` string (403), `/terminals/run-step`, workflow
    steps on both tiers (YAML steps and the run-step calls a `.py` script
    dispatches), which inherit the ceiling of the terminal that started or
    resumed the run (the MCP workflow tools and `cao workflow` from inside a
    terminal send `caller_id`), the `memory_manager` sidecar (bounded by its
    primary's recorded ceiling) and remote placement (`caller_ceiling`). A
    refused step settles FAILED with the refusal text instead of escaping the
    engine.
  - **Declaring a ceiling.** Profiles declare it with `delegateTools`; the
    built-in `supervisor` role defaults to `*` and every other role to its own
    list, so the documented supervisor → developer pattern and every shipped
    example keep working. `cao launch` prints the ceiling as `Delegates:`;
    `Terminal` responses carry `delegate_tools`; `/health` advertises
    `features: ["delegation_ceiling"]`.
  - **Install-time providers.** A delegated Kiro CLI or OpenCode CLI launch
    whose installed agent file grants more than the bounded allowlist is
    refused with the reinstall remedy, because those providers run the
    installed file, not the request. A bounded Kiro or OpenCode launch whose
    agent file is missing, unreadable or unparseable is refused the same way
    (fail closed) rather than skipping the comparison; operator launches keep
    the launch-time warning.
  - **Vocabulary.** MCP references are compared with the resolver's selector
    semantics (`@plugin-*` covers `@plugin-search`, `@server` covers
    `@server/tool`; a pattern-shaped child entry is covered only by an identical
    or bare-`*` grant). The issue #141 behaviour (a child `allowedTools: ["*"]`
    is not collapsed to the parent's list) is kept within the parent's ceiling.
  - **Durability.** The starting terminal is journaled on the run row
    (`workflow_run.caller_id`, migration at server start) so a resumed run
    re-binds to the original caller, and a script-tier run-step whose run has
    no live record after a restart is refused. The idempotency fingerprint
    hashes `caller_ceiling` and `delegating_terminal_id` when supplied, so two
    keyed creates that differ only in the bounding terminal collide (409)
    instead of resolving to the first one's terminal.
  - **Operator form of the in-session create.** `POST
    /sessions/{name}/terminals:operator` adds a terminal to an existing session
    as the operator (the Web UI's Add Agent button uses it): a distinct sub-path
    that records the profile's declared ceiling like `POST /sessions` and
    answers 400 when the request also names a caller (`caller_id`,
    `caller_ceiling`, `delegating_terminal_id` or a callback environment).
  - **Memory sidecar visibility.** Under a primary whose ceiling does not cover
    the sidecar's `@cao-mcp-server, fs_read, fs_list` (for example
    `workflow_scout`), `POST /sessions?memory_manager=true` reports
    `memory_manager: {"state": "refused", "detail"}` on the response and
    `cao launch --memory` prints the refusal as a warning; before, the launch
    reported success and the sidecar silently never existed.
  - **Guards against the class recurring.** `test/test_launch_path_invariant.py`
    enumerates every terminal-launch path from the source and fails on one whose
    launch call or HTTP payload does not carry a ceiling key and is not a
    classified operator path; `test/services/test_delegation_forwarding_invariant.py`
    checks on every run that the ceiling arguments reach `create_terminal` and
    cause the refusal; `test/api/test_web_client_contract.py` posts the shipped
    Web UI's request shapes (read from `web/src/api.ts`) at the real routes, so a
    route tightening that breaks a first-party UI action fails CI.
  - **Breaking changes.**
    1. A user-authored restricted role or profile that launches wider children
       is now refused with a message naming the parent, the child, the exceeding
       tools and the remedy (add `delegateTools` to the parent profile and
       relaunch it).
    2. Terminals created before the upgrade have no recorded ceiling and are
       bounded by their own recorded `allowedTools` until relaunched; a
       pre-upgrade row with neither column recorded cannot delegate until
       relaunched (the profile on disk is never consulted for an existing
       terminal).
    3. `assign`/`handoff` with `target_host` send the caller's ceiling as
       `caller_ceiling` and refuse to place work on a node whose `/health` lacks
       the feature, and the receiving node refuses a remote-shaped create
       (callback env present) that omits the ceiling, so mixed-version fleets
       must upgrade the worker nodes first.
    4. Workflow steps started from inside a CAO terminal inherit that terminal's
       ceiling rather than running unbounded.
    5. `POST /sessions/{name}/terminals` requires `caller_id`; operators use
       `POST /sessions` for a new session or `POST
       /sessions/{name}/terminals:operator` for an existing one. Web UI builds
       older than this release cannot add an agent to a session against a server
       with this change (upgrade both together).
  - **Residual.** `caller_id` and `caller_ceiling` remain client assertions
    under the shared bearer, and "bounded" means bounded at the level the
    provider enforces (soft-enforcement providers such as Codex and Antigravity
    CLI restrict by prompt only). Binding caller identity to an authenticated
    terminal is tracked in #965.
- A profile's `tools:` allowlist is now enforced for every CAO MCP tool, not
  just the delegation tools (`assign`, `handoff`, `assign_elastic`,
  `create_ephemeral_agent`, `workflow_run`/`resume`/`start`) that #769/#811
  already checked. Provider-native tool restrictions can't name an MCP tool
  (`get_disallowed_tools` skips every `@`-prefixed entry), so a bound terminal
  whose allowlist omitted `@cao-mcp-server` could still reach `memory_store`,
  `memory_forget`, `delete_terminal`, `workflow_cancel`, and the rest of the
  surface. One `on_call_tool` middleware now gates every `cao-mcp-server` tool
  on the caller's allowlist, deferring to the same policy function #769 added,
  so a tool registered later is covered by default. The callback protocol
  (`send_message`, `complete_assignment`, `workflow_return`,
  `answer_user_prompt`) and the independently-granted `discovery` tools
  (`list_siblings`, `update_metadata`) are carved out, matching documented
  behavior. Denied calls now surface as an MCP `ToolError` rather than a
  `{"success": false, "error": ...}` result for the previously-gated seven.
  `cao-ops-mcp-server` is unaffected — it is a separate, operator-granted
  control plane. (#671)
- New `Actions Security` CI job runs zizmor 1.30.1 over `.github/` on every PR
  and push to `main`, failing on Medium-or-higher findings. Accepted findings
  are listed with reasons in `.github/zizmor.yml` (checkout credential
  persistence, the workflow-level `security-events: write` in `ci.yml`, and
  the npm cache in the release build), each a tracked follow-up rather than a
  silenced result.

- `settings.json` is now written atomically at mode 0600 through the shared
  locked atomic writer by both of its writers (the settings service and
  `cao config set`), so a symlink planted at that path is replaced rather than
  followed, the file is private like `.env` and the database, and the two
  writers serialize on one lock. Under `logs/terminal/`, the per-terminal
  `.log` is created 0600 and opened with `O_NOFOLLOW`, so a symlinked log path
  is refused instead of appended through, and every write re-applies 0600 to
  the open descriptor so a log left at 0644 by a terminal running across the
  upgrade is tightened on its next write. The `.scrollback` and
  `.snapshot.json` sidecars written at teardown are published 0600 through
  the new lock-free `unlocked_atomic_write` (unique temp file plus
  `os.replace`, a planted symlink is replaced); they deliberately skip the
  cross-process lock because each terminal gets fresh sidecar names and the
  locked writer keeps one lock file per target for good, which would have
  grown `locks/` by two files per teardown with nothing to reap them.
  Existing 0644 `settings.json` and `.log` files are tightened on the next
  write; sidecars are rewritten whole at 0600.
- `delete_terminal`, `answer_user_prompt` and `send_message` (explicit
  `receiver_id`) now refuse a target outside the caller's assign/handoff tree:
  a terminal may act on itself, on terminals it created (locally or on a
  `target_host` node), and (for `send_message`) on the terminal that created
  it. The documented peer flow of issue #432 is kept: when the caller's
  profile grants `discovery`, `send_message` also accepts a sibling that
  `list_siblings` returns for the caller, checked by exact membership at send
  time. `GET /terminals/{id}` gains `callback_terminal_id`, the cross-node
  creator read from the `CAO_CALLBACK_TERMINAL_ID` the supervisor injected,
  which is how a remote node recognises the supervisor deleting its worker
  (`caller_id` is `null` on such rows); a remote node that does not report
  the field, or has restarted since the worker was created, refuses the
  delete. Operators and external MCP clients without `CAO_TERMINAL_ID` are
  unchanged. The `cao` CLI commands that reach these paths are bound the same
  way when run from a shell inside a CAO pane: `cao agent cancel <id>` (both
  the interrupt and `--delete`). Supersedes #607 (shpalac), whose
  own-terminal-only rule would have blocked in-terminal supervisors.

- Require `shell-quote ^1.11.0` in the documentation toolchain to fix
  CVE-2026-102422, with comment-boundary and ordinary-argument regressions.
  No runtime agent dependency or security-gate policy changes.

- Workflow execution and resumption through MCP now enforce the calling
  terminal's existing `@cao-mcp-server` or `*` grant, including installed
  profiles. Restricted callers can no longer bypass direct-delegation checks
  through `workflow_run`, `workflow_resume`, or `workflow_start`. Operator
  calls remain unchanged, and ephemeral delegation still requires its separate
  opt-in (#892).

- **Kiro CLI, the default provider, now applies the CAO tool policy.** `cao
  install --provider kiro_cli` writes the resolved `allowedTools` into the agent
  JSON's `tools` field, which is what Kiro lets the agent *have* (`allowedTools`
  only names what runs without a prompt, and CAO launches `--trust-all-tools`),
  so a restricted role has no shell, write or network tool to call: on kiro-cli
  2.25.0 a `code_supervisor` gets `read`/`glob`/`grep`/`knowledge` plus
  `@cao-mcp-server`, and `@builtin` becomes the harmless chrome
  (`goal`/`introspect`/`todo_list`) rather than every built-in, shell included,
  which is what a bare `@builtin` means in Kiro. `subagent` and `use_aws` gate
  with `execute_bash`, `code` (it can rewrite files) with `fs_write`,
  `knowledge` with `fs_read`. Both the current names and the older
  `fs_read`/`fs_write`/`execute_bash` aliases are written so 2.22 and 2.25
  read the same grant; an unrestricted policy still writes `["*"]` and an
  explicit profile `tools` list still wins. Kiro moves from **None** to
  **Hard (install time)** in SECURITY.md and docs/tool-restrictions.md, next to
  OpenCode: the policy is the installed agent's, and `--allowed-tools` or a
  role override at launch does not change it. **Reinstall your Kiro profiles**:
  one installed before this change still carries `tools: ["*"]`; `cao launch`
  and the server warn when they find one and keep treating that terminal as
  unrestricted. The Kiro e2e restricted case asserts bash is refused again
  (#836, follow-up to #824)

- **Agent plugin git sources are allowlisted by scheme and host.** The plugin
  resolver handed the source string to `git clone` unchanged, and for git the
  text before `://` is a transport: `file://` read any repository the server
  user could, `git://` opened a TCP connection from the server to any host and
  port it could reach, and the `ext::` helper runs a command wherever git's
  protocol policy allows it; `--` on the argv guards against option injection
  only. The surface is default-off (`CAO_AGENT_PLUGINS_ENABLED`) and, with auth
  on, needs `cao:write`, but with auth off any local caller of `POST /plugins`
  could reach it, and `"kind": "git"` skipped the CLI's shape check. A plugin is
  now cloned only over `https://` or `ssh://` (URL or scp-style) from an allowed
  host (`github.com` by default; `CAO_PLUGIN_ALLOWED_HOSTS` replaces the list),
  with no query, fragment or embedded credential, the clone target is rebuilt
  from the validated parts, and every `git` CAO runs is pinned with
  `GIT_ALLOW_PROTOCOL=https:ssh` and `http.followRedirects=false` so the rule
  holds inside git as well. Same posture as the profile downloader's
  `CAO_PROFILE_ALLOWED_HOSTS` guard. Reported by Chowdhury Faizal Ahammed
  through the AWS Vulnerability Reporting Program; thank you. (#847)

- **an unknown `role` no longer falls open to unrestricted `["*"]`.** Omitting
  `role` still uses developer defaults. A typo or a role that is not defined
  now raises `ValueError` on install, launch, and delegation, so providers no
  longer skip native deny flags. **Breaking:** profiles that previously
  launched because an undefined role fell open to `["*"]` now fail closed.
  Define the role under `agents.roles` (or the legacy flat `roles` key), or
  omit `role` for developer defaults. An explicit `allowedTools` list still
  wins and does not raise. (#746)

## [2.5.0] - 2026-08-28

### Added

- MiniMax Code (`mcode`) provider with per-terminal authentication and profile
  isolation, model and MCP configuration, multi-turn TUI orchestration,
  supervisor/worker E2E coverage, and provider documentation (#624)
- Oh My Pi (`omp`) provider with additive native configuration, profile MCP extension wiring, lifecycle detection, and supervisor/worker orchestration support (#559)
- Add the official xAI Grok Build CLI as the `grok_cli` provider, including
  isolated per-terminal MCP configuration, native hard tool restrictions,
  multi-turn TUI support, orchestration e2e coverage, and provider docs.
- async run submit, discovery, and live event following (#505) (#525)

- rewrite the cao tui front door in Rust (#547)

- worktree_service.py + use_worktree on handoff/assign (Phase 1 of #100) (#495)

- group/metadata fields + list_siblings discovery tool (#432) (#433)

- add profile frontmatter validation and schema endpoints (#575)

- durable run journal with event log and playback (#504) (#526)

- add official xAI Grok CLI support (#596)

- add Oh My Pi provider (#572)

- add tool-restrictions example demonstrating per-role access (#635)

- add cao-session-liveness for verifying session state (#646)

- deterministic Python workflow replay (#583 Bolt 1) (#628)

- add MiniMax Code provider (#625)

- per-agent reasoning effort via claudeConfig (#283)

- add ops-mcp example for external session management (#647)

- add scope-guarded profile write endpoints (#585)

- semantic colour layer, folded pickers, and reveal-before-run (#556) (#564)

- resume a prior Claude Code conversation in the supervisor (#666)

- apply the new CAO logo across the docs site, READMEs, and dashboard (#686)

- frozen execution manifest, plan approval, and frozen run memory (#583 Bolt 2) (#650)

- Add `cao agent assign|handoff|send-message|status|result|cancel` CLI
  commands as a fallback for in-session MCP orchestration when a terminal's
  `cao-mcp-server` connection is unavailable. Same behavior as the
  `assign`/`handoff`/`send_message`/`delete_terminal` MCP tools, backed by a
  shared `utils/orchestration` implementation module so neither entry point
  can drift from the other (#616)


### Changed

- drop the _origin_authority wrapper, document when the scheme guard applies (#669)


### Documentation

- stop the documented unit-test command from selecting e2e tests (#679)

- add a contributor blog to the documentation site (#685)


### Fixed

- `list_sessions` no longer issues one terminal query per tmux session, and both terminal reads now state their oldest-first order instead of inheriting it. The per-session `list_terminals_by_session` call inside ownership enrichment cost a query per session on a path that `GET /sessions` and the fleet snapshot both poll; it is now a single read bounded to the live sessions, so the cost scales with the sessions being listed rather than with the whole terminals table (rows for sessions tmux no longer reports accumulate, because `cleanup_service.cleanup_old_data` only runs at server startup). The ordering half matters because **a session's first terminal is normally its conductor** (index 0 is its oldest surviving row; if the conductor's own terminal is deleted, the oldest remaining worker takes that slot) and five consumers depend on it: `list_sessions` reports the earliest terminal carrying an `agent_profile` or `working_directory` as the session's owner (#497), `cao session status` and `cao session list` label it the Conductor over HTTP, flow recycling decides whether to kill a session by whether it is busy, and the fleet-panel example sends messages to it. That order was previously implicit in SQLite's row layout, so adding an index — the obvious reaction to a slow per-session lookup — could have silently changed which terminal a session advertised as its owner, and ordering by the terminal `id` (a `uuid4` prefix) would have made it a random one outright. Both reads now order by insertion, which is creation order. Swallowed-exception logs on this path also keep their tracebacks, so a database or pane failure is diagnosable from the log instead of only by reproducing it (#629)

- kiro_cli no longer passes `--legacy-ui`, which silently disabled every MCP tool. The flag is mutually exclusive with the `--agent-engine=v2` CAO pins (kiro-cli exits with `Conflicting options: --legacy-ui cannot be used with --agent-engine=v2`), and on its own it implicitly selects the **v1 agent engine, which exposes no MCP tools to the model**. Since CAO's whole orchestration surface (`assign`, `handoff`, `report_outcome`, `list_outcomes`, `store_lesson`) is delivered over MCP, affected agents started cleanly — the MCP server still booted and logged `✓ cao-mcp-server loaded` — and then reported "no such tool" for everything CAO gave them. Observed as a silent 7-day self-learning outage before the flag combination began erroring outright. The startup consent dialog `--legacy-ui` used to suppress is auto-answered after launch instead (#557), so nothing is lost by dropping it. Also removes the `--legacy-ui` retry on startup timeout: a "successful" retry would land on the MCP-less engine, turning a loud timeout into an agent that looks healthy and cannot orchestrate, so initialization now raises. `--legacy-ui` is correspondingly no longer a probed wrapper capability, which additionally unblocks wrappers that do not advertise it
- tmux listing parse failures are retried once and reported as a distinct condition instead of surfacing as a bare `ValueError` that reads like "session not found" one layer up. libtmux 0.53.1+ zips `parse_output`'s fields with `strict=True`, so any short row (a pane or session vanishing mid-listing, or trailing fields tmux omits) raised `ValueError: zip() argument 2 is shorter than argument 1` — which propagated through `server.sessions`/`window.panes`, blocked launches outright, and left the pipe-liveness watchdog unable to tell a genuinely-gone session from a transient parse failure. Adds `TmuxLookupError` and routes the listing reads in `clients/tmux.py` through a single retry-and-classify wrapper; a failed `create_session` no longer leaves an orphaned tmux session that blocks relaunching the same name. Also caps `libtmux<0.53.1`, the last release that zips non-strict (caom-anv)
- Codex handoff extraction now skips native TUI activity cells without relying on an English verb allowlist, including when the model's reply starts with prose (#545)
- `list_sessions` ownership metadata now persists the effective canonical launch directory, stays stable after pane `cd`, and purges stale terminal rows before same-name session relaunches so reused sessions report the new directory/profile (#497)
- make session teardown atomic so tmux and the terminal registry can no longer diverge (#498). `delete_session` previously trusted a pre-loop liveness reading and an unverified `kill_session` result, so a session could survive while its registry rows were deleted (orphaned tmux session) or vice versa (ghost rows that later misattributed a reused session name). Now: session creation and session teardown are mutually exclusive per session *name* (a concurrent launch can no longer interleave with a teardown of the same name), `kill_session` returns True only once the session is confirmed gone, and registry rows are deleted only *after* that confirmation. **Error-contract change:** a teardown whose tmux kill cannot be confirmed now raises (surfaced as HTTP 500 on `DELETE /sessions/{name}`) instead of reporting success — the registry rows are left intact and the operation is safe to re-run, which reconciles the survivor. Backend authors: `TerminalBackend.kill_session` must not return True for a merely-dispatched kill
- stop initialize() from blocking the shared event loop (#451)

- route memory plugins through the backend abstraction (fixes silent no-op on herdr) (#554)

- stop inlining developer_instructions, use a temp file + command substitution (#540)

- build the bundled binary on install, not only at release (#560) (#561)

- bump js-yaml to 4.3.1 and make the Trivy gate legible (#568) (#569)

- make libtmux listing parse failures retryable, not fake "not found" (#555)

- auto-answer --trust-all-tools startup consent dialog (#557)

- gate docs site deploy off by default on forks (#574)

- pin nanoid >=3.3.17 via npm overrides (CVE-2026-67213) (#576)

- detect status from rendered screen (#579)

- skip native activity rows in handoff extraction (#545)

- don't tear down a session over an unrecognized startup prompt (#538) (#539)

- clean up terminal when output extraction fails (#613)

- require read scope on sensitive read endpoints when auth enabled (#606)

- prevent YAML frontmatter injection in flow creation (RCE) (#604)

- replace vulnerable image-size dependency (#622)

- require bearer token on terminal WebSocket when auth enabled (#608)

- surface working_directory and agent_profile on list_sessions (#497)

- detect the runtime approval prompt codex 0.147.0 actually renders (#567)

- report output-extraction failures as 500, not 404 (#630)

- block cross-origin state-changing HTTP requests (CSRF) (#605)

- make _origin_authority total against a malformed Origin (#656)

- recognize 0.149 idle composer (#655)

- make the same-origin check scheme-aware (#658)

- bound the probe-throws-because-gone liveness storm (#598)

- make session teardown atomic so tmux and the registry cannot diverge (#498)

- re-deliver a prompt the OpenCode handoff worker never received (#670)

- route Hermes and status through backend (#678)

- isolate suite from persisted CAO settings (#684)

- enable mouse scrolling and cancel copy mode before orchestrated input (#676)

- drop the repo URL from the social card (#688)

- validate and contain filesystem paths derived from profile names (GHSA-6m35-gcf5-xm75) (#695)

- install a host Python in build-wheels so the post-build wheel assertion can run at all
  (the macOS runners ship only `python3`, so `python scripts/build_tui.py check` exited 127)

- set MACOSX_DEPLOYMENT_TARGET per matrix leg so delocate's minimum-OS check matches the Rust
  binary's actual floor instead of cibuildwheel's 10.9 default

- stop building and requiring a Windows wheel, and refuse Windows at import with an
  explanation: four modules import `fcntl` at module scope and the backend is tmux, so the
  sdist fallback installed but could not import

- stop building and requiring a macOS x86_64 (Intel) wheel: `cryptography` ships no
  Intel-macOS wheel at 49.0.0 or above, and CAO floors at `cryptography>=50.0.0` for two HIGH
  CVEs, so an Intel Mac cannot resolve its dependencies from wheels at all. Intel Macs now get
  a clean "no matching distribution" from pip rather than a wheel that installs and then fails.
  Every wheel CAO publishes is now both built and executed by CI.


### Other

- Clarify Oh My Pi CLI reference in README (#631)

- Pin the truncation lookahead boundary (#660)

- wait for the server to exit before asserting the absence (#683)

## [2.4.1] - 2026-08-04

### Fixed

- force fast-uri 3.1.5 in aidlc-portfolio examples (#551) (#552)


### Other

- bump cryptography from 48.0.1 to 50.0.0 (#548)

- bump fast-uri from 3.1.4 to 3.1.5 in /docusaurus (#549)

- bump postcss from 8.5.21 to 8.5.25 in /docusaurus (#550)

- release v2.4.1

## [2.4.0] - 2026-08-04

### Added

- memory + stub providers (#348 B2) (#416)

- API routes + OKF/Obsidian/GraphML sinks (#348 B3) (#424)

- add read_session_output tool for typed worker-output readback (#422)

- Sigma renderer + web graph view + projection cache (#348 B4) (#442)

- script-tier run surface + author shim — U5+U6 (#312) (#399)

- runtime inputs + cao-workflow authoring skill (#420) (#450)

- AG-UI protocol adapter + generative UI — PR #387 Phase-A (reconciled) (#436)

- add source-aware `cao update` command (#26) (#445)

- add profile discovery via cao profile find + find_prof… (#438)

- validate Markdown links repository-wide (#474)

- secret scanning + leak-response runbook (#457) (#477)

- AG-UI Phase 2 — L2 construct library (#458) (#485)

- modernize integration for herdr 0.7.x (broadcast events, api snapshot, native --env) (#502)

- add agent profile routing (#486)

- add an explicit model override to handoff/assign (#501)

- make CAO_HOME_DIR env-overridable (#467)

- pass model and initial message when launching sessions (#513)

- opt-in self-learning loop — outcome capture, retrospection, instruction promotion (#514) (#515)

- add read-only profile search, template and preview endpoints (#523)

- add explicit v2/KAS engine selection (#470)

- add AI-DLC portfolio orchestration example (#521)

- typed memory relationship store (#511) (#524)


### Changed

- extract local-store persistence into profile_store (#543)


### Documentation

- add Simplified Chinese README (#439)

- add tags and capabilities to aws example profiles (#484)

- improve README and documentation navigation (#472)

- reconcile historical implementation records (#499)

- sync provider lists/tables with all 9 registered providers (#490)

- add Docusaurus documentation site and interactive courses (#531)

- link the documentation site from both READMEs (#536)


### Fixed

- sync devcontainer feature version with pyproject.toml on release (#419)

- TOML-escape MCP command/args/env in -c overrides (#404)

- roll back DB terminal row when create_terminal fails (#421)

- stop logging full send_keys payloads at INFO (#427)

- enable Jinja2 autoescape in agent-profile scaffolding (#429)

- make Jinja2 autoescape safety net real + lock it with a test (#429 follow-up) (#434)

- stop bump_version clobbering mypy python_version (#435)

- clear CodeQL clear-text-storage false positive in memory tests (#142) (#440)

- honor frontmatter provider with flag > frontmatter > default precedence (fixes #414) (#431)

- attach terminals through configured backend (#417)

- self-healing pipe-pane liveness watchdog (fixes #388) (#397)

- allow containerized/wrapped provider agents to initialize (#400) (#428)

- gate first paste on real input readiness (settle check) (#441)

- validate MCP server names and env keys in -c override paths (#426)

- kill orphaned window on init failure for new_session=False (harness-control#186) (#446)

- isolate wait_until_input_ready in claude_code init-timeout tests (#452)

- repair metadata projections after database replacement (#449)

- scrub personal PII from provider fixtures + add recurrence guard (#456)

- inline select_autoescape so bandit B701 recognizes the autoescape config (#462)

- inherit supervisor working directory server-side in run_agent_step (#423)

- colocate CodeQL path-injection guards with filesystem sinks (#166/#167/#168) (#461)

- exclude own-line effort footer from response-marker detection (#466)

- content-based staleness guard prevents stale COMPLETED (#407) (#480)

- detect trust prompt v2 + block delivery into dead terminals (#482)

- verify deferred-init worker started and re-submit dropped input (#479)

- oversize pyte screen to 400x200 so taller attached terminals reach IDLE (#478)

- bottom-anchor dialog detection + plan-approval dismissal (#405) (#481)

- gate live integration tests + classify trust-all-tools dialog (#483)

- suppress and dismiss startup update-available dialog (#488)

- add autouse fixture to strip leaked CAO env vars (#489)

- suppress pytest warnings summary in pre-push hook to avoid BlockingIOError (#491)

- validate CAO terminal ID before API requests (#475)

- use paste-buffer -p instead of hand-crafted bracketed-paste markers (fixes #413) (#430)

- prevent deferred-init retry loop from re-pasting into working OpenCode workers (#496)

- bound graph lint projection (#507)

- skip bracketed-paste wrap when the pane is a bare shell (#500)

- mock cleanup-nudge lookup in assign tests to stop live-server leakage (#508)

- submit orchestrated/flow tasks reliably on Gemini 3.x agy (#517)

- make the state-detection rolling buffer size configurable, raise default to 32KB (#425)

- detect v0.145 idle composer at startup (#527)

- reset backend registry singleton between tests (#522) (#528)

- inter-process-safe atomic read-modify-write for memory/skill files (caom-47e) (#492)

- upgrade postcss to >=8.5.18 in web (#535)

- validate Origin on terminal WebSocket to block cross-site WebSocket hijacking (CWE-1385) (#533)

- convert kimi/antigravity/copilot startup-prompt handling to async (#509)


### Other

- bump mcp from 1.26.0 to 1.28.1 (#455)

- bump postcss from 8.5.16 to 8.5.25 in /cao_mcp_apps (#530)

- pin paste submission overrides (#544)

- release v2.4.0

## [2.3.0] - 2026-07-12

### Added

- add reconciliation sweep for orphaned PENDING messages (#266)

- add provider support (#272)

- add herdr terminal backend with event-driven inbox delivery (#271)

- bundle built-in memory plugins for Claude Code, Kiro, and Codex (#269)

- Web UI support for the memory system (#290)

- Phase 3 — LLM wiki compile, cross-references, lint, audit log, scoring (#285)

- add Cursor CLI as a first-class provider (#296)

- pyte rendered-screen status detection (closes #287) (#293)

- gate network egress behind a web_fetch tool category (#311)

- discover skills from extra_skill_dirs (mirror extra_agent_dirs) (#277)

- pass per-agent config overrides via codexConfig (#278)

- add optional Session Name field to the Spawn Agent dialog (#279)

- worker status/output tools + orchestration worker profiles (#324)

- spec grammar + run_agent_step substrate (#312 Bolt 1) (#320)

- authoring, persistence & structured returns (#312 Bolt 2) (#326)

- add Antigravity CLI (agy) provider (#323)

- wiki self-healing — `cao memory heal` (Phase 4 U1) (#306)

- sandboxed host-rendered fleet UI (SEP-1865) + capabil… (#332)

- cross-project federation — FEDERATED scope (Phase 4 U3) (#314)

- canonical-source fidelity + host-delegated dogfooding (#347)

- orchestration run engine (#312 Bolt 3 / N5) (#329)

- rename cao flow → cao schedule with deprecated alias (#380)

- cross-node fleet coordinator (bootstrap + AI conductor) (#365)

- scope the per-agent skill catalog via a profile allowlist (#351)

- Open Knowledge Format (OKF) export/import (#345) (#384)

- durable run journal + resume (#312 N6) (#372)

- script-tier journal extension (#312 C3/U3) (#391)

- script linter + run-step env guard (#312 B2: U1+U2) (#394)

- fleet web panel + live console (#366)

- enable/disable an agent-profile directory (closes #280, #281) (#368)

- script-tier execution engine — U4 runner (#312) (#396)

- GraphView contract + provider/sink registries (#348, B1) (#402)


### Documentation

- add per-scope store samples, on-disk comparison, SQLite architecture diagram (#355)

- add AWS cloud-ops agent examples with config (#377)

- fleet coordinator guide (docs/fleet_instructions.md) (#367)

- draft CHANGELOG for v2.3.0 (#418)


### Fixed

- stop TestPyPI squats breaking the release smoke test (#270)

- handle v0.136+ TUI footer and skip MCP tool-call markers … (#274)

- mark messages DELIVERED before send_input to stop double delivery (#265)

- address CodeQL command-injection and URL-sanitization … (#288)

- structural callback routing for worker agents (#284) (#289)

- auto-detect server backend + herdr reconcile fixes (#309)

- detect TUI idle state without falling back to --legacy-ui (#330)

- harden Claude and OpenCode status detection (#327)

- stop echoed system prompt from short-circuiting trust dialog (#319)

- allow permissionMode to override yolo in claude_code provider (#322)

- adopt vite 8 / vitest 4 and restore the 90% coverage floor (#346)

- also deny Claude Code's renamed subagent tool (Agent) (#350)

- accept workspace-trust dialog so init doesn't hang (#364)

- dismiss startup upgrade-reminder dialog so init doesn't hang (#363)

- read herdr native status in all providers (#359) (#361)

- add --version/-V option (#354) (#379)

- dismiss startup feedback survey so init doesn't block (#371)

- non-blocking reader loop + event-loop-safe teardown (fixes #382) (#383)

- fix: unblock multi-agent orchestration on kiro-cli 2.11 — event-loop deadlock, serial/timed-out assign, and provider output/status detection (#390)

- background task ("✻ Waiting for N workflows") no longer reads as COMPLETED (fixes #392) (#393)

- validate user-derived path components to close CodeQL path-injection alerts (#401)

- launch bundled cao-mcp-server without a per-launch network fetch (#403)


### Other

- Potential fix for code scanning alert no. 66: Uncontrolled command line (#275)

- bump starlette from 0.49.1 to 1.0.1 (#276)

- Event-driven architecture: rebase onto main + green the suite (continues #115) (#273)

- bump esbuild, @vitejs/plugin-react and vite in /web (#295)

- bump pyjwt from 2.12.0 to 2.13.0 (#301)

- bump python-multipart from 0.0.27 to 0.0.31 (#302)

- bump cryptography from 46.0.7 to 48.0.1 (#303)

- bump starlette from 1.0.1 to 1.3.1 (#304)

- bump form-data from 4.0.5 to 4.0.6 in /web (#305)

- Add configurable server timeouts and file-based Claude Code prompt delivery (#318)

- fix kiro/q integration tests (mock_db signature + event-loop starvation) (#333)

- bump happy-dom from 15.11.7 to 20.10.6 in /cao_mcp_apps (#341)

- Remove Amazon Q CLI and Gemini CLI providers (#353)

- quickly remove some comments (#370)

- Unify CAO configuration into a single source of truth (#357) (#381)

- bump ws from 8.20.0 to 8.21.0 in /web (#398)

- [Feat] cao profile — profile lifecycle management (#395)

- release v2.3.0

## [2.2.0] - 2026-06-02

### Added

- Add Opencode provider label to Web UI (#217)

- add install with pypi in README.md (#214)

- Build an MCP server for cao operations (#166)

- shell command tracking, flow recycling fixes, and inbox delivery reliability (#230)

- auto-delete handoff terminals with snapshot-based restore (#233)

- enhance DashboardHome with filtering, sorting, grouping, and session deletion (#200)

- persistent agent memory system (Phase 1) — foundation (#245)

- forward env vars to supervisor and child agents (#259)

- SQLite metadata, BM25 fallback, context-manager injection (#254)

- auto-derive CORS origins from cao-server --host/--port (#261)

- Official devcontainer feature for CAO (#260)

- eager inbox delivery for providers that buffer input during processing (#251)

- Phase 2.5 hardening (#262)


### Documentation

- add external tool integration guide for CAO skills (#241)

- fix web UI build instructions and add 404 troubleshooting (#252)

- add Hermes Agent as worked example (#253)


### Fixed

- detect TUI Initializing... to prevent false IDLE (#211) (#215)

- start panes at 220x50 to avoid kiro-cli SIGWINCH input death (#216) (#218)

- Add a poller to opencode CLI inbox delivery to drain s… (#210)

- resolve profile.provider in create_session() (#198)

- wait for idle before tmux attach on non-headless launch (#220) (#221)

- fix mcp worker provider resolution (#224)

- harden agent-profile install against SSRF and path inje… (#226)

- isolate GEMINI.md per terminal in a dedicated workspace (#227)

- guard agent-name path lookups against traversal (#228)

- fix ops mcp profile provider resolution (#229)

- fix handoff hang for Q Developer Pro — Credits marker not emitted in TUI mode (#238)

- filter environment to prevent 'command too long' errors (#246)

- default TERM to xterm-256color for tmux PTY attach (#256)

- make network allowlists configurable via env vars (#255)

- resolve profile.provider regardless of yolo/allowed-tools branch (#257)

- reject send_message when receiver_id equals sender (#24) (#263)


### Other

- [Docs]Reorganize README, split detail into topic docs, and add control-plane overview (#225)

- bump python-multipart from 0.0.26 to 0.0.27 (#232)

- bump urllib3 from 2.6.3 to 2.7.0 (#234)

- bump authlib from 1.6.11 to 1.6.12 (#236)

- bump idna from 3.10 to 3.15 (#247)

- Add optional permission_mode field to AgentProfile for claude_code provider (#244)

- Add optional codexProfile field to AgentProfile for codex provider (#250)

- Fix/codeql 66 tmux name validation (#258)

- bump vitest from 3.2.4 to 4.1.0 in /web (#267)

- Fix/resolve provider explicit override (#268)

## [2.1.1] - 2026-04-28

### Added

- Add OpenCode CLI provider support (#193)

- add PyPI publish workflow and update pyproject.toml (#123)


### Fixed

- honour profile.provider when --provider flag is not given (#196)

- eliminate PROCESSING false-positives from compaction and /exit (#199)

- honor --yolo and profile.model at launch (#201)

- recognise Copilot v1.0.31+ status bar and breadcrumb as footer lines for idle detection (#184)

- fix the cliff github api timeout with env GITHUB_TOKEN for git cliff to pickup. Add retry mechanism in script (#212)


### Other

- Feat/publish cao to pypi (#209)

- bump postcss from 8.5.8 to 8.5.12 in /web (#208)

- switch to deploy key to bypass commit to main (#213)

- release v2.1.1

## [2.1.0] - 2026-04-22

### Added

- Add support for skills (#145)

- Build support for external plugins (#172)

- add cao session command, HTTP API refactor, and kiro-cli fixes (#187)


### Documentation

- add managed skills to README, restore developer.md orch… (#170)

- cut 2.1.0 release notes (#195)

- correct 2.1.0 entry — remove unmerged feature, fix refs (#197)


### Fixed

- Bundle built WebUI assets within Python wheel (#169)

- prevent stale processing spinners from blocking inbox delivery (#104) (#106)

- structural PROCESSING detection immune to ❯ position race (#177)

- read GEMINI.md for Gemini skill catalog injection assertion (#180)

- gracefully handle missing agent profiles in CAO store (#186)

- handle Kiro CLI 2.0 Credits-before-separator layout (#188)

- honor profile.model at terminal creation (#189)

- position-aware 'Kiro is working' check prevents stale PROCESSING blocking handoffs (#185)

- prevent false-positive IDLE on shell prompt during startup (#190)

- only kill sessions this call created on cleanup (#191)


### Other

- bump pytest from 8.4.2 to 9.0.3 (#173)

- bump python-multipart from 0.0.22 to 0.0.26 (#175)

- bump authlib from 1.6.9 to 1.6.11 (#178)

- bump python-dotenv from 1.1.1 to 1.2.2 (#194)

## [2.0.2] - 2026-04-10

### Added

- Support agent-profile environment variable injection and loading (#156)

- add cao-provider skill for new CLI agent providers (#154)

- add full TUI mode support with --legacy-ui fallback (#159) (#163)


### Fixed

- improve Web UI terminal scroll and paste reliability (#162)


### Other

- Fix/providers endpoint missing entries (#158)

- bump vite from 6.4.1 to 6.4.2 in /web (#160)

- bump cryptography from 46.0.6 to 46.0.7 (#165)

## [2.0.1] - 2026-04-03

### Added

- add allowedTools — universal tool restriction across … (#125)


### Fixed

- add --legacy-ui flag for new Kiro CLI TUI compatibility (#138)

- add new TUI fallback patterns + fix #137 exception handling  (#140)

- replace WAITING_USER_ANSWER regex to prevent stale scrollback false positives (#142)

- honor child allowedTools=["*"] instead of inheriting parent restrictions (#141) (#144)

- clarify prompt, add --auto-approve, document TOOL_MAPPING (#146)


### Other

- bump cryptography from 46.0.5 to 46.0.6 (#135)

- bump pygments from 2.19.2 to 2.20.0 (#136)

- bump fastmcp from 2.14.5 to 3.2.0 (#139)

## [2.0.0] - 2026-03-26

### Added

- add Gemini CLI provider (#102)

- Support provider override in agent profiles for cross-provider workflows (#101)

- add Kimi CLI provider (#113)

- add copilot_cli provider (#82)

- add Web UI dashboard with configurable agent directories (#108)

- auto-inject sender terminal ID in assign and send_message (#98)


### Documentation

- add cross-provider example profiles and fix missing gemini_cli in README (#109)


### Fixed

- accept IDLE or COMPLETED during terminal init (#111)

- add extraction retry for TUI-based providers (Gemini CLI) (#117)

- add CodeQL SafeAccessCheck guard for path injection (#121)

- add DNS rebinding protection via Host header validation (#124)

- pin trivy-action to SHA instead of mutable master ref (#126)

- handle bypass permissions prompt on startup (#119) (#120)

- bump vite 5→6.4.1 and vitest 2→3.2.4 to fix esbuild vulner… (#129)


### Other

- Fixes the `400 Bad Request` error when launching agents in directories outside `~/`, such as `/Volumes/workplace` on macOS.  (#110)

- bump black from 25.9.0 to 26.3.1 (#114)

- bump pyjwt from 2.11.0 to 2.12.0 (#118)

- bump authlib from 1.6.7 to 1.6.9 (#122)

- bump requests from 2.32.5 to 2.33.0 (#130)

- Docs/update readme and changelog (#132)

- Docs/update readme and changelog (#133)

## [1.1.1] - 2026-03-09

### Fixed

- Fix regex to catch Claude Code Processing spinner (#92)

- Update failing Q CLI unit tests due to working directory validation (#94)

- Update Codex TUI footer detection for v0.111.0 (#99)


### Other

- bump authlib from 1.6.6 to 1.6.7 (#97)

## [1.1.0] - 2026-02-27

### Added

- add --dangerously-skip-permissions, --yolo flag, tmux paste fix, and dep upgrades (#76)

- rewrite Codex provider, framework improvements, security fix, and docs (#77)

- add CLI commands, shell safety fixes, agent profiles, and docs (#83)


### Fixed

- detect active permission prompts using line-based counting (#71)


### Other

- bump cryptography from 46.0.1 to 46.0.5 (#72)

- add comprehensive unit tests, E2E tests, and CI workflows (#81)

## [1.0.3] - 2026-02-09

### Fixed

- Synchronize status detection with response completion (#62)

- update IDLE_PROMPT_PATTERN_LOG to match actual kiro-cli ANSI output (#65)

- prevent permission prompt pattern from matching stale prompts (#69)


### Other

- replace chunked send_keys with paste-buffer for instant delivery (#67)

## [1.0.2] - 2026-02-05

### Added

- add dynamic working directory inheritance for spawned agents (#47)


### Fixed

- Handle CLI prompts with trailing text (#61)

## [1.0.1] - 2026-02-02

### Fixed

- release workflow version parsing (#60)


### Other

- bump authlib from 1.6.4 to 1.6.6 (#51)

- bump urllib3 from 2.5.0 to 2.6.3 (#52)

- Remove unused constants and enum values (#45)

- bump starlette from 0.48.0 to 0.49.1 (#53)

- bump werkzeug from 3.1.1 to 3.1.5 (#55)

- bump python-multipart from 0.0.20 to 0.0.22 (#58)

- Escape newlines in Claude Code multiline system prompts (#59)

## [1.0.0] - 2026-01-23

### Added

- async delegate (#3)

- add badge to deepwiki for weekly auto-refresh (#13)

- add Codex CLI provider (#39)

- add changelog and automated release workflow (#50)


### Changed

- rename 'delegate' to 'assign' throughout codebase (#10)


### Fixed

- Handle percentage in agent prompt pattern (#4)

- resolve code formatting issues in upstream main (#40)


### Other

- Initial commit

- Initial Launch (#1)

- Inbox Service (#2)

- tmux install script (#5)

- update README: orchestration modes (#6)

- Update README.md (#7)

- Update issue templates (#8)

- Document update with Mermaid process diagram (#9)

- Adding examples for assign (async parallel) (#11)

- update idle prompt pattern for Q CLI to use consistent color codes (#15)

- Add comprehensive test suite for Q CLI provider (#16)

- Add code formatting and type checking with Black, isort, and mypy (#20)

- Make Q CLI Prompt Pattern Matching ANSI color-agnostic (#18)

- Add explicit permissions to workflow

- Kiro CLI provider (#25)

- Add GET endpoint for inbox messages with status filtering (#30)

- Adding git to the install dependencies message (#28)

- Bump to v0.51.0, update method name (#31)

- accept optional U+03BB (λ) after % in kiro and q CLIs (#44)
