# Outward actions

## What exists

`cao act check` measures a push or a pull request before it is sent: files and lines, outgoing
commits, secret patterns, `.github` changes and the state of the target. It ends in a decision by
your own rules: allow, ask or refuse. `cao act rules` shows and confirms these rules.

`cao act propose` saves a pull request that an agent wants to open, with a copy of its commits, its
title and its text. A person reads it with `cao act status` and can end it with `cao act reject`.
Nothing is sent. The code is in `src/cli_agent_orchestrator/services/actions/`. See [outward actions](../act.md).

## How a user reaches it

`cao act check open_pr` or `cao act check push_branch`, in a clone. Both need
`--workplace`, `--repo`, `--base` and `--branch`. For `open_pr`, also pass
`--title-file` as shown in the [outward actions guide](../act.md). It is off until
`cao config set act.enabled true`. It needs no `cao-server`. `--online` makes one read with `gh`.

`cao act rules --workplace NAME` shows where the rules file is and what it says. Write the file by
hand, then run `cao act rules confirm --workplace NAME` in a terminal and type `yes`.

`cao act propose open_pr` takes the options of `check` without `--local-base` and `--online`, and
makes that one read with `gh` unless it stops earlier.
`cao act status` lists what waits, and `cao act status ID` shows one in full.

## How to drive it

This uses a scratch CAO home and a scratch repository, and stays offline:

```bash
(
set -eu
fmap_action=$(mktemp -d) || exit 1
trap 'rm -r -- "$fmap_action"' EXIT
export CAO_HOME_DIR="$fmap_action/cao"
cd "$fmap_action"
git init -q -b main
git config user.name "Feature map check"
git config user.email "feature-map@example.invalid"
echo one > app.txt && git add . && git commit -qm first
git switch -qc fix/login && echo two >> app.txt && git commit -qam "Fix the login"
cao config set act.enabled true
cao act check push_branch --workplace shop --repo acme/shop --base main --local-base main \
  --branch fix/login || [ "$?" -eq 3 ]
)
```

The check itself exits with code 3:

```text
Preview · acme/shop · fix/login → main
Decision: refuse · branch_owner_unknown · not measured: offline, base_assumed
1 file, about +1 −0 against local main
Outgoing commits: 1
Secret scan: nothing found so far, but not everything was scanned
Destination unknown
Fast-forward: unknown
incomplete: offline · GitHub was not asked; add --online for one read
incomplete: base_assumed · what the local base holds was not scanned; GitHub may lack some of it
Measurement incomplete · nothing was sent · exit 3
```

`cao act status` then prints `Nothing waits for a person`. To see a proposal, run
`cao act propose open_pr` in a clone of a GitHub repository that your `gh` login can read, and then
`cao act status ID`. It only reads there. [Outward actions](../act.md#propose-a-pull-request) shows
both outputs.

## What usually lies

- Symptom: exit code 0, but the push must not go out. Cause: 0 says that everything was measured,
  and a complete check can hold a blocker (`cli/commands/act.py:327`). Fix: read the decision.
- Symptom: a rule covers the action, but the decision is not `allow`. Cause: a refusal and a change in
  `.github` come before every rule, and a file that changed after the confirmation has no active
  rules (`services/actions/decision.py:94-108`). Fix: read the codes after the decision.
- Symptom: a change with an image asks although a rule covers it. Cause: CAO can't read the file, so
  a person has to look (`services/actions/decision.py:24`). With a blocker or another
  missing fact it refuses. Fix: none; look at the file.
- Symptom: ordinary code such as `token = read()` asks as `possible_secret`, although a rule covers
  it. Cause: `bearer_token` and `secret_assignment` are broad (`services/actions/models.py:70`).
  Fix: none; look at each place. A pattern that is not in this list refuses.
- Symptom: a push is always refused. Cause: CAO doesn't record yet who opened a branch
  (`branch_owner_unknown`, `services/actions/decision.py:88-90`). Fix: none yet.
- Symptom: a secret is reported in a line you didn't touch. Cause: the file is new at that path, for
  example renamed, or a line of the same match changed (`services/actions/git_facts.py:348-375`).
  Fix: look at the line.
- Symptom: nothing was found, but it doesn't say `no pattern match`. Cause: not everything was
  scanned, for example offline or in a shallow clone (`services/actions/measure.py:120`). Fix: fetch,
  and use `--online`.
- Symptom: the outgoing commits are more than the pull request seems to hold. Cause: offline, a
  local base that is behind GitHub leaves out too little (`services/actions/measure.py:91-98`). Fix:
  fetch, or use `--online`.
- Symptom: a change with an image is never complete. Cause: a text scan can't read it, so it
  reports `content_opaque` and `lines_unknown` (`services/actions/git_facts.py:113-121`,
  `services/actions/measure.py:112-113`). Fix: none; look at the file yourself.
- Symptom: a rule allows it, but the proposal still waits. Cause: `propose` saves everything that
  isn't refused as waiting (`services/actions/proposals.py:115`). Fix: none; that is meant.
- Symptom: the branch has a new commit, but `status` shows the old one. Cause: a proposal is a copy
  (`services/actions/proposals.py:97`). Fix: reject it and propose again.
- Symptom: `status ID` shows the text, but no size and no secret scan. Cause: the clone was deleted
  or moved, and the copy borrows its older history (`services/actions/git_facts.py:163`). Fix:
  reject it and propose again.
- Symptom: the same proposal gives back an old id. Cause: an identical one waits already
  (`services/actions/proposals.py:112`). Fix: none; use that id.
