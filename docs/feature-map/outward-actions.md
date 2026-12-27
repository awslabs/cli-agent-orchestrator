# Outward actions

## What exists

`cao act check` measures a push or a pull request before it is sent: files and lines, outgoing
commits, secret patterns, `.github` changes and the state of the target. It sends nothing. The
code is in `src/cli_agent_orchestrator/services/actions/`. See [outward actions](../act.md).

## How a user reaches it

`cao act check open_pr` or `cao act check push_branch`, in a clone. It is off until
`cao config set act.enabled true`. It needs no `cao-server`. `--online` makes one read with `gh`.

## How to drive it

This uses a scratch CAO home and a scratch repository, and stays offline:

```bash
export CAO_HOME_DIR="$(mktemp -d)" && cd "$(mktemp -d)"
git init -q -b main && echo one > app.txt && git add . && git commit -qm first
git switch -qc fix/login && echo two >> app.txt && git commit -qam "Fix the login"
cao config set act.enabled true
cao act check push_branch --workplace shop --repo acme/shop --base main --local-base main \
  --branch fix/login
```

Output, with exit code 3:

```text
Preview · acme/shop · fix/login → main
1 file, about +1 −0 against local main
Outgoing commits: 1
Secret scan: nothing found so far, but not everything was scanned
Destination unknown
Fast-forward: unknown
incomplete: offline · GitHub was not asked; add --online for one read
incomplete: base_assumed · what the local base holds was not scanned; GitHub may lack some of it
Measurement incomplete · nothing was sent · exit 3
```

## What usually lies

- Symptom: exit code 0, but the push must not go out. Cause: 0 says that everything was measured,
  and a complete check can hold a blocker (`cli/commands/act.py`, `check`). Fix: read the reasons.
- Symptom: a secret is reported in a line you didn't touch. Cause: the file is new at that path, for
  example renamed, or a line of the same match changed (`services/actions/git_facts.py`,
  `scan_outgoing_history`). Fix: look at the line.
- Symptom: nothing was found, but it doesn't say `no pattern match`. Cause: not everything was
  scanned, for example offline or in a shallow clone. Fix: fetch, and use `--online`.
- Symptom: the outgoing commits are more than the pull request seems to hold. Cause: offline, a
  local base that is behind GitHub leaves out too little. Fix: fetch, or use `--online`.
- Symptom: a change with an image is never complete. Cause: a text scan can't read it, so it
  reports `content_opaque` and `lines_unknown`. Fix: none; look at the file yourself.
