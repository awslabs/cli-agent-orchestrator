---
feature: auth
title: Set up control-plane authentication and network access
applies_to: cao session list, cao launch, cao workflow runs, server /sessions and /health
user_steps: [3, 4, 6]
consent_before: [3, 4, 5, 6, 7, 8]
touches: [server and client process environments, browser token, network allowlists]
undo: true
---

# Set up control-plane authentication: a runbook an agent can follow

Ask your agent to "help me turn on CAO authentication". See
[Auth and network configuration](../configuration.md#auth-auth--env-var-only),
including its Clients paragraph for the Web UI token. The user handles all
credentials privately.

**Why a runbook.** CAO auth is off by default: any local process or user that
reaches the port can call the API, including terminal keystroke injection.
Writing `auth.*` or `network.*` into `settings.json` has **no runtime effect**.
With a server-only token, every client fails with a 401 until it gets the
same token, and a local token copied into every new agent pane can be read by
any process in those panes.

## Before you start

- Use local-token mode for a shared workstation where all clients may have
  the same full-access credential. It grants **all scopes**; for distinct read
  and write identities, use an IdP instead. Keep the server loopback-bound;
  consult the user before any reverse-proxy or remote exposure.
- Plan a controlled restart of the shared server and a restart of each client,
  including in-pane MCP hosts. Never interrupt a running session without the
  user's OK. macOS or Linux only; otherwise stop and ask.
- In IdP mode the operator provisions `CAO_AUTH_JWKS_URI` (or `AUTH0_DOMAIN`),
  `CAO_AUTH_AUDIENCE`, `CAO_AUTH_ISSUER`, and a suitable machine bearer in
  `CAO_AUTH_LOCAL_TOKEN`. CAO validates RS256 signature, audience, issuer and
  expiry; this guide does not configure an IdP or request an identity token.

### Rules for the agent

Stop at the first failed check. Get explicit OK before changes, restart,
launch, browser setup or undo (steps 3–8). The user creates and distributes
the credential and supplies it to the browser: **never** ask to see, paste,
print, echo, record or log a token. Do not read process environments. Report
variable **names** and HTTP status codes only. Ask one question at a time.

> **User step.** The user's terminal, service manager and browser handle the
> token, not this agent. Wait for confirmation before checking anything.

## The steps at a glance

1. Back up and identify the actual server.
2. Probe the build and confirm the intended mode.
3. The user provisions one token for server and all clients.
4. The user restarts the server and clients.
5. Check an unauthenticated refusal and authenticated CLI and in-pane MCP.
6. The user verifies the Web UI with its tab-only token.
7. Tighten network access; widen only what a real client needs.
8. Undo only with the user's OK.

## 1. Back up and find the server

Follow [Back up `settings.json`](snippets.md#back-up-settingsjson), then
[Find the server's Python](snippets.md#find-the-servers-python). Keep the
process's start line and the backup result. The backup gives you a safety
copy for any later settings changes.

**What you should see:** an identified Python/CLI pair and the backup or
absence marker path from the shared settings section. If the server is absent,
ask how the user starts it; never guess a service manager or replace another
installation's server.

## 2. Probe the build and decide

```bash
cao session list --help
cao workflow runs --help
cao launch --help
curl -sS -o /dev/null -w '%{http_code}\n' "http://127.0.0.1:${CAO_API_PORT:-9889}/health"
```

**What you should see:** command help succeeds and `/health` answers `200`.
Health is deliberately public even with auth enabled: do **not** use it as
evidence of successful authentication. If the API is unreachable, stop here.
Discuss the risk of a full-access token being copied into **every agent pane**
before the user consents to local-token mode.

## 3. The user provisions the credential

> **User step.** In a private interactive shell the user generates the token
> without printing it. They configure the *same* token in the server's process
> environment and each CLI and MCP host process through their own secure
> service-manager or secret-store procedure. This example generates one token
> for a foreground server and clients started from **that same shell**; do not
> run it separately for each process:
>
> ```bash
> export CAO_AUTH_LOCAL_TOKEN="$(openssl rand -hex 32)"
> ```

**What you may check yourself:** only that the user confirms the variable
name is provisioned in each required process; never inspect the value, a
secret file or a process environment. When an IdP is selected instead, the
user supplies `CAO_AUTH_JWKS_URI` or `AUTH0_DOMAIN`, plus
`CAO_AUTH_AUDIENCE`, `CAO_AUTH_ISSUER`, and a machine JWT in
`CAO_AUTH_LOCAL_TOKEN` with the needed scopes. Do not generate an arbitrary
local secret in IdP mode: it would not pass the IdP signature check.

## 4. The user restarts and reconnects

> **User step.** The user restarts the server **the way it was already
> started**, with the provisioned credential in its process environment, and
> restarts or reconnects external CLI/agent/MCP clients from a matching
> authorized environment. Follow [Restart the server and wait for `/health`](snippets.md#restart-the-server-and-wait-for-health)
> with the user's OK. Never terminate a process merely because its name
> matches `cao-server`.
>
> Sessions started before the restart and their workers keep the session's
> original environment and miss the newly provisioned `CAO_AUTH_LOCAL_TOKEN`.
> With the user's OK, shut down each affected session by name and launch it
> again from the authorized environment. For a pane started after the restart,
> restart or reconnect its MCP host using
> [Reconnect your MCP connection](snippets.md#reconnect-your-mcp-connection).

**What you may check yourself:** `/health` returns `200`. After the restart,
re-run [Find the server's Python](snippets.md#find-the-servers-python) and use
its new `PID` to run `ps -o lstart= -p "$PID"`. Confirm its start time is
after the change. This **does not** prove auth is on; step 5 does. If the
server did not restart, stop rather than testing the old instance.

## 5. Prove the three non-browser paths

Run the shell commands in steps 5 and 6 from an authorized client shell with
`CAO_AUTH_LOCAL_TOKEN`. If the agent started outside that environment, the
user can restart it from there and have it resume at step 5, or run the
commands and paste the output. Keep the token private.

Use the scope-gated `/sessions` route for the unauthenticated `curl` check.
This request sends no bearer header even when the shell has the token.

```bash
curl -sS -o /dev/null -w '%{http_code}\n' "http://127.0.0.1:${CAO_API_PORT:-9889}/sessions"
cao session list
cao workflow runs --json
```

**What you should see:** `401`, then two successful authenticated CLI reads.
`cao workflow runs --json` may return an empty list. When either CLI command
runs without a credential, its error contains `The cao-server requires
authentication (401) and CAO_AUTH_LOCAL_TOKEN is not set in this shell`.
Stop and have the user fix that client's environment.

For an actual in-pane check, start a *new* supervised session only with the
user's OK (substitute a profile that already has `cao-mcp-server`, their
installed provider and a fresh session name). This check applies to that new
session. Relaunch affected older sessions as described in step 4. Check
`cao session list` first and choose another name if it is already in use.

```bash
cao session list
cao launch --agents <installed-supervisor-profile> --provider <installed-provider> --headless --session-name <auth-smoke-session>
cao session send cao-<auth-smoke-session> "Call the workflow_list tool from cao-mcp-server and reply with only its ok value and the number of runs."
```

On a real-credential-free scratch rehearsal only, use `mock_cli` as the provider.
Do not print a process environment or credential-bearing terminal output.

**What you should see:** `workflow_list` returns `ok: true` and a `runs`
array, even when empty. `ok: false` or 401 means that pane's MCP process
does not have an authorized token: stop and correct its environment with the
user. Successful CLI reads alone do not establish that in-pane MCP works.
With the user's OK, stop **only the newly launched smoke session** and check
that it is no longer listed:

```bash
cao shutdown --session cao-<auth-smoke-session>
cao session list
```

`mock_cli` can rehearse delivery of the `session send` command, but cannot
prove that a real provider-side MCP host forwards the token. Leave that
verification pending until the real-provider run succeeds.

## 6. The user checks the Web UI

> **User step.** In the bundled Web UI's Settings page, the user enters their
> credential into **Server Access Token** privately. The browser keeps it in
> the current tab's `sessionStorage`; the user verifies the session list and
> terminal viewer load and a harmless authorized action succeeds. They should
> not put a token into a chat message, screenshot or browser log.

**What you may check yourself:** from the authorized client shell, check the
Web UI's underlying API route without showing the response or token:

```bash
printf 'header = "Authorization: Bearer %s"\n' "$CAO_AUTH_LOCAL_TOKEN" | curl --config - -sS -o /dev/null -w '%{http_code}\n' "http://127.0.0.1:${CAO_API_PORT:-9889}/sessions"
```

**What you should see:** `200`. This proves the API accepts the bearer but
**not** that a browser saved it or that a WebSocket attached; leave those
checks pending until the user confirms them. Standard `curl -H` arguments
would expose the bearer in process listings; this form passes the header on
stdin from shell-builtin `printf`, without a temporary heredoc file. URL fragments are also supported
by CAO but this guide avoids putting credentials into URLs entirely.

## 7. Review network allowlists

All four lists extend built-in defaults; they are read from server process
variables at startup, **not** from `settings.json`. Keep loopback defaults
unless an actual blocked client needs a narrowly chosen entry:

| Variable | Built-in defaults | Widen only for |
| --- | --- | --- |
| `CAO_ALLOWED_HOSTS` | `localhost`, `127.0.0.1` | A trusted reverse-proxy Host header |
| `CAO_CORS_ORIGINS` | local ports 3000, 5173 and 5174 (`localhost`, `127.0.0.1`) | A separately hosted browser origin |
| `CAO_WS_ALLOWED_CLIENTS` | `localhost`, `127.0.0.1`, `::1` | A trusted Docker or proxy client IP |
| `CAO_WS_ALLOWED_ORIGINS` | no extra origins; same-origin and permitted CORS origins still work | A trusted external PTY viewer origin |

**What you should see:** each additional entry is a specific host, IP or
origin the user recognizes; no wildcard `*` by default. A WebSocket attach
grants terminal write access; auth does **not** replace client-IP, Host or
Origin checks. If a reverse proxy must forward client scheme/IP, discuss
`CAO_FORWARDED_ALLOW_IPS` for only its trusted IP with the user. A changed
server variable needs step 4's approved restart and step 5's checks again.

## 8. Undo

Undo is a security downgrade: with auth fully off, any local process or user
that reaches the port can call the API again. Tell the user this first and get
their explicit consent to the downgrade before any undo action below.

Only with the user's explicit OK, stop the step-5 smoke session if it is
still running (and only if you launched it), then check that it is gone:

```bash
cao shutdown --session cao-<auth-smoke-session>
cao session list
```

The user removes the token from their service
manager, clients and browser tab; revoke/rotate it if it may have reached an
untrusted pane. They reverse any allowlist extensions, then restart with the
same guarded procedure in step 4. Restoring the settings backup from step 1
is only needed if another approved change edited that file.

**What you should see:** `/health` still returns `200`; with auth fully off,
the unauthenticated `/sessions` read returns `200`, **not** `401`. Report the
downgrade explicitly.

## Symptom → fix

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `/health` works but `/sessions` is 401 | Auth is active, client sent no bearer | Ask the user to provision that client in step 3 |
| CLI works, in-pane MCP returns 401 | Pane's MCP process lacks the bearer | For a session started before the restart, get the user's OK, shut it down by name, and relaunch it. For a newer pane, restart or reconnect its MCP host. See step 4. |
| Web UI sessions fail but CLI works | Browser tab lacks Server Access Token | User performs step 6 |
| Browser PTY is denied after 200 API reads | Client IP or Origin is not permitted | Review only the corresponding allowlist in step 7 |

## FAQ

**Can the agent do the whole thing?** No: only the user provisions credentials,
restarts shared processes and enters a browser token.

**What leaves this machine?** IdP mode fetches the IdP's public signing keys
(JWKS); tokens are verified locally. A remote browser/API client sends a bearer to this server.
Any process inside a pane can read its inherited local token.

## Report to the user

Report auth mode, names of variables provisioned, 401/200 checks, CLI and
in-pane MCP result, any pending Web UI check and the allowlist decisions;
never report a credential value or bearer-bearing URL.
