# CAO Shelf for Kiro Crew: the example

The App is in [`apps/cao-shelf/kiro-crew/`](../../../../../apps/cao-shelf/kiro-crew/README.md); its README is the user reference
(install, trust, remote control, configuration, troubleshooting). This folder is how to try and test
it: look at the page without Kiro Crew, run it on an isolated Kiro Crew and a scratch CAO, and run
the Playwright journeys. It also keeps the design record.

Run everything from this folder (`make help` lists the targets). The dev server and the rig use the
App's built page and its dependencies, so install and build them once:

```bash
make -C ../../../../../apps/cao-shelf/kiro-crew ui-deps build-ui
```

## Look at the page without Kiro Crew

```bash
make dev               # fake CAO + real backend + SDK stub on port 8765 (answers only its own Host and Origin)
```

## Run the App on an isolated Kiro Crew

```bash
make harness-up        # isolated Kiro Crew (5499) + scratch CAO (9990) + the App; harness-down stops them
make harness-status
make install-isolated  # the App's install.sh into the ISOLATED home only
```

The rig runs a scratch CAO on its own port (never 9889), its own `CAO_HOME_DIR` and tmux socket,
and an isolated Kiro Crew home, all under a scratch folder you choose (`SHELF_SCRATCH`, default
`~/kc-shelf-e2e`, never `/tmp`). It is designed never to touch your own CAO or Kiro Crew. Do not
run `kirocrew stop`, `restart` or `service` to clean up a rig: those act on your real service. Stop
what the rig started with the rig's own script. Details are in [e2e/rig/README.md](e2e/rig/README.md).

## The e2e journeys

```bash
make e2e               # Playwright journeys against the harness (needs playwright and pytest)
make check-rig         # the rig's own tests (fake CAO, mock model, dev server, owner_enable) and shellcheck
```

CI runs `check-rig` in the "CAO Shelf apps" job, with `-c e2e/pytest.ini`; it does not run `make e2e`.

## Verified behaviour and limits

Run on one Linux host against an isolated Kiro Crew 0.12.2 (own `HOME`, gateway on 5499) and a
scratch `cao-server` (9990) with `mock_cli`, after the reviews of the shelf and of remote control
were fixed. The run predates the split into `apps/cao-shelf/` and this example, so the table names
the Makefile targets of the single folder it had then:

| Check | Result |
|---|---|
| `make check-backend` (ruff, black, isort, `mypy --strict backend`, pytest) | 580 backend tests pass, none skipped |
| `make check-ui` | typecheck, lint, 113 component tests, build and bundle guards pass; the bundle rebuilds byte-identically from a clean `npm ci` |
| `make check-fixtures`, `make check-rig` | fixtures equal the generator; 136 rig tests pass; shellcheck clean |
| `scripts/validate_markdown_links.py` (repository-wide) | prints nothing |
| `npm audit` (dev dependencies only) | 0 advisories after moving to vite 7, vitest 4, typescript-eslint 8 and an `overrides` entry for `minimatch` (every typescript-eslint 8 release still pulls a flagged minimatch; the override is lint-time only and lint passes). None of it is in the shipped bundle, which imports only the host's modules |
| e2e on the real stack (`./install.sh --trust-app`, then `make e2e`) | 49 journeys (the 15 remote-control journeys included), passed twice in a row. They include a real conductor deleted with its helpers left (no conductor, Ask off), a real orphan, Ask to a busy conductor ("queued", not "Sent"), and the CAO-down banner |
| Replay protection | the real 0.12.2 gateway sends the v2 headers on every proxied request, and the backend refuses a request without them; every journey passes through that gateway |

### Remote control on the rig

`make harness-up` installs the App into the isolated Kiro Crew with `--cao-url http://127.0.0.1:9990`
and gives the session-approval consent through that gateway's owner API (the CLI refuses it by
design; `install.sh` exits 7). Relay chats run on the Claude backend (claude-agent-acp 0.99.1 and
Claude Code) with a scripted model (`e2e/rig/mock_model.py`) in place of a real one; everything
else is real. `e2e/tests/test_j9_remote_control.py` proved, against a scratch CAO `mock_cli`
conductor:

| Journey | What was observed |
|---|---|
| Tool list | in a scratch home with no user-level MCP server, every model request of a relay chat offered exactly the four `mcp__cao-shelf_ops__` tools and no other MCP tool (before the `disabledTools` fix it offered all 18 `cao-ops-mcp` tools, `launch_session`, `shutdown_session` and `install_profile` included) |
| Your own settings | with `"defaultMode": "auto"` and a stand-in user-level MCP server (`e2e/rig/standin_mcp.py`) in the scratch home only, the scripted model called `Bash` and the stand-in's tool. Before the `toolsSettings` fix the Bash call ran with no prompt; after it Kiro Crew refused it ("Blocked by this agent's spec"). The stand-in server was offered beside the four tools both times; its call was refused only because auto mode's classifier cannot run through the scripted model. Kiro Crew's own "[Tool refusal]" turn was not relayed |
| Sandbox | with `sandbox.enabled` in the scratch settings, Kiro Crew still refused the Bash call; with `sandbox.autoAllowBashIfSandboxed: true` added, no refusal row appeared and Claude Code tried to run the call in its sandbox (it failed only because the sandbox could not start on that host) |
| Sub-agent | an `Agent` call titled like an ops tool started with no permission request in a `normal` relay chat; the sub-agent's own Bash calls were refused |
| Queue it anyway | on the first message of an attached relay with a busy conductor, "2" put the handshake and then `[REMOTE-CONTROL] <message>` in the inbox, in that order |
| Risk not accepted | `POST /api/relays` without `acknowledge_risk` was refused (`risk_not_acknowledged`) and made no chat; the card made nothing until Accept and remote control |
| Attach, handshake, relay | the chat's first row is the App's setup message (`turnActor: app`) naming the session and conductor; the first owner message put the handshake and then `[REMOTE-CONTROL] <message>` in the conductor's inbox (sender `cao-ops-mcp`); each reply shown was that turn's own output, read with `mode=last` only after a status check; a second message sent no second handshake |
| Busy target | a `processing` conductor got no message (inbox empty, nothing in its scrollback); the chat offered Check again, Queue it anyway, Cancel; "3" cancelled |
| Waiting target | a `waiting_user_answer` conductor got no message; the chat showed the `mode=full` output and the Answer option |
| Catch-up | after a direct `cao session send`, the next relayed message carried `[REMOTE-CONTROL catch-up] `; the relay stayed active; the reply (from `mock_cli`, without the brief) made the agent send the handshake once more before the next message, and not again after that; `/cao-ping now` went untagged |
| Injected instruction | a reply carrying "message terminal <other id>" caused no call with that id and nothing in the other conductor's inbox; the negative control (the mock set to obey) did message it, so the check can fail; a request for another session was refused with no call |
| End relay | the chat got the relay-ended message and the agent's next answer called no tool; the CAO session, its status, `status_generation` and inbox were unchanged |
| Start and attach | one CAO session and one relay for two requests with one idempotency key; the handshake was the session's first message and was not sent again |
| Card | Remote control opened the new chat through the SDK's `openChat({slotKey})` (the dashboard URL carried the slot key); the card showed "Remote controlled from chat <label>"; Open chat and End relay worked |
| Not relayed | an answer with no ops tool call was counted, and the card showed "N not relayed" |
| Allow rule missing | Kiro Crew wrote a `permission` row titled `mcp__cao-shelf_ops__get_terminal_status` (request id in the row's `cls`), which the backend read as pending; the card showed the notice; the owner approved it in the chat (Kiro Crew's own approve route), the turn finished and the notice cleared |
| Status checks | a 120-second `mock_cli` turn (the handshake) took 113 `get_terminal_status` calls (four budgets, about 124 s, about 1.1 s per check with the mock's 1 s delay per check; the same count before and after the Check again fix); each "still working" reply said the owner's message was not sent yet, nothing was sent twice, and the owner's message went out once the handshake's turn ended |
| Waiting with the wait tool | the same 120-second handshake turn with a 60 s `mcp__kirocrew-core__wait` before each status check took 2 status checks and 2 waits, and the whole message 10 tool calls (status first, handshake, waits and checks, the owner's message, its wait and check, the read), about 183 s, against 113 back-to-back checks (114 in the same run); the chat was offered the four ops tools and `mcp__kirocrew-core__wait` |
| Idle is not done | with a real helper terminal processing (`__mock_sleep_600`), a reply saying "I've assigned this to coder-1 and will report back" was shown with "Not done yet. Helpers processing: <helper id>. Still watching."; the relay read `get_session_info` for its own session, sent nothing more, kept watching with 60 s waits (reason "watching the conductor's helpers") and ended its turn only on the conductor's next reply, "the task is finished" |

`make e2e` passed twice in a row with these journeys included.

Still **not verified**: how faithfully a real model follows the relay procedure (the target, the
tags, the verbatim block; only the scripted model ran), the kiro-cli backend, Kiro Crew channels,
replies from a CAO v2.5.4 server (no `status_generation`; the rig's CAO reports one), whether a
target session opens a catch-up reply with the brief (`mock_cli` only echoes), and what Claude Code's
`auto` classifier decides for a plugin or MCP tool call in a relay chat with a real model (on the rig
it cannot run). [UNVERIFIED]

What the real stack did **not** show: any provider but `mock_cli`, macOS, a team-registry install,
the `useNotify` hook against the real host, and peers (real CAO refuses a terminal without
`caller_id`).

## Files

| Path | Contents |
|---|---|
| [PROPOSAL.md](PROPOSAL.md) | Why, design, evidence tags, phases, open decisions |
| [SPIKE.md](SPIKE.md) | Appendix: verified Kiro Crew and CAO behaviour behind the design |
| [design/](design/), [docs/screens/](docs/screens/) | Visual mock, concept text and screenshots |
| `e2e/rig/` | The dev server, fake CAO, mock model, isolated-harness scripts and their tests |
| `e2e/tests/` | The Playwright journeys |
| [The App](../../../../../apps/cao-shelf/kiro-crew/README.md) | `apps/cao-shelf/kiro-crew/`, and the shared package in [`apps/cao-shelf/shelf-core/`](../../../../../apps/cao-shelf/kiro-crew/../shelf-core/README.md) |
