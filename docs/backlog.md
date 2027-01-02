# Manual backlog

The backlog records long-lived work in a workplace. Each item has an approval,
a frozen check, and a projection that the server refreshes. Requests record
operator intent. The server marks an item done when its frozen check passes.

## Set it up with three commands

`cao workplace init`, `cao-server` and `cao launch` set it up. Two more commands put a
first item on the list. Use your own terminal, not an agent's.

You need:

- a [provider](../README.md) that is installed and signed in, such as Kiro CLI or Claude Code;
- a profile for the conductor, the agent that works through the list. This page uses
  `code_supervisor`; install it with `cao install code_supervisor`;
- a project folder that you control.

1. In the project folder, choose a name for the workplace:

   ```bash
   cao workplace init demo
   ```

   It shows which settings it wants to change and asks before it writes them.

2. When it says that it is waiting, start the server in a second terminal. If a
   server already runs without these settings, restart it.

   ```bash
   cao-server
   ```

   Setup then registers the folder and prints the next commands.

3. Back in the first terminal, put a first item on the list and approve it. The check
   says when the item is done: here, when the project folder has a file `hello.txt`.

   ```bash
   cao backlog add first:hello --workplace demo --title "Write hello.txt" \
     --check '{"kind":"artifact_present@1","path":"hello.txt"}'
   cao backlog approve first:hello --workplace demo
   ```

   Both answer `pending`. The server applies them about 2 seconds later, and
   `cao backlog list --workplace demo` then shows the item as `ready`.

4. Start the conductor. Setup prints this line for your folder and provider:

   ```bash
   cao launch --agents code_supervisor --working-directory /path/to/project --workplace demo --provider claude_code
   ```

   It asks you to confirm, starts the agent and makes it the workplace's conductor.
   `--provider NAME` picks the program that runs the agent. Without it, CAO uses the
   profile's provider, or Kiro CLI. When setup finds exactly one provider on this
   machine, it fills in the name.

5. Say this to the conductor:

   > For workplace demo, use `backlog_list` to find the next approved item, start it with
   > `backlog_start`, and tell me what needs my approval.

What to know about `cao workplace init`:

- `--dry-run` shows the plan and changes nothing. `--root DIR` names another folder.
- The settings count for everything in this CAO home. It turns on `tasks.enabled`,
  `backlog.enabled`, `backlog.attempts.enabled` and `backlog.mcp.enabled`, and it sets
  `backlog.wake.mode` to `dry_run` when that is absent or `off`. It turns on the event
  journal only when `events.enabled` isn't set. A journal that you turned off stays off.
- A second question offers real wakes: when the conductor ends a turn, CAO
  [hands it ready work](#handing-work-to-the-conductor). Both questions default to no.
- It asks at a terminal, and refuses a pipe and an agent's terminal. This is advisory,
  like the other operator commands.
- It never starts or stops a server. It waits up to 3 minutes for one on this machine.
  If it stops before the folder is registered, run the command it prints. Running it
  again is safe.
- It refuses a `settings.json` that is a link or isn't valid, and leaves it as it is.

What to know about `cao launch --workplace`:

- It always asks, also with `--auto-approve` or `--yolo`. It uses the workplace's folder
  unless you pass `--working-directory`.
- It starts nothing while a live conductor is bound, and prints how to replace that one.
  If it can't find that conductor's session, it names the conductor before it asks. Answer
  no if that conductor still runs.
- If two launches run at the same time, both agents start and the later one becomes the
  conductor.
- If the agent starts but can't be bound, it keeps running, and the command to bind it is
  printed.

To turn the backlog off, run `cao config set backlog.enabled false` and restart the
server. Your list stays saved.

## Enable and run it by hand

Set both flags in the server's settings.json and restart.

```json
{"backlog": {"enabled": true}, "tasks": {"enabled": true}}
```

| Startup settings | Available operations |
|---|---|
| Backlog absent or off | Backlog routes return 404, OpenAPI omits them, and the CLI group is hidden. |
| Backlog on, tasks absent or off | Only the status route and CLI command report `tasks_required`. |
| Both on | The full API and CLI are available and the server runs refreshes. |

Both flags require the JSON boolean `true`. The CLI reads its local settings
for command discovery. The server uses its startup snapshot. Turning backlog
off and restarting disables the feature and leaves its data available for
re-enable.

Run the following commands from a shell outside CAO terminals. Use an existing,
dedicated directory that the operator controls for checked artifacts.

```bash
cao backlog workplace add demo --root /path/to/checked-artifacts
cao backlog add roadmap:demo/example --workplace demo --title "Produce the result" \
  --check '{"kind":"artifact_present@1","path":"result.txt","min_bytes":1}'
cao backlog approve roadmap:demo/example --workplace demo
cao backlog refresh --workplace demo
cao backlog show roadmap:demo/example --workplace demo
```

After the first refresh the example is `ready`. Create a nonempty
`result.txt` under the registered root and refresh again. The item is
`done`. Use `cao backlog history KEY --workplace SLUG` to inspect its check
receipt and `cao backlog request REQUEST_ID --workplace SLUG` to inspect a
pending, applied, or rejected request. The server also refreshes at startup,
every five minutes, and after a two-second debounce on new requests.

A person check uses `person_accepted@1` with `who` set to
`local-operator` and a short `ask`. Approve the item, refresh to freeze the
check, inspect it, and run `cao backlog accept KEY --workplace SLUG`.
The next refresh evaluates the saved acceptance. Acceptance applies to one
workplace, item, and frozen check hash.

## Git checks

A `git_contains@1` leaf is done when a commit is on a local branch, for
example when your work has landed on `main`:

```bash
cao backlog add kit:example --workplace demo --title "Land the change" \
  --check '{"kind":"git_contains@1","repo":".","commit":"FULL_40_HEX_SHA","ref":"main"}'
```

- `repo` is a git repository below the registered root, as a relative path;
  `.` is the root itself. Paths with `..`, empty or `.` segments are refused.
  A symlink that leads out of the root is refused when the item is added
  (`invalid_check`). Any other symlink on the way to the repository is
  accepted then, but at refresh the leaf reads `unknown`
  (`source_unavailable`). A path may not contain a colon (`:`): CAO sets
  `GIT_CEILING_DIRECTORIES` so that git does not search above the repository,
  and git splits that list on colons. The repository's own `.git` file or
  symlink, or its alternates, may still point outside the root, so protect the
  root: anyone who can write in it can make the leaf pass.
- `commit` is a full 40-character lowercase SHA-1. A short SHA is refused.
- `ref` is a branch name, read as exactly `refs/heads/REF`. It defaults to
  `main`. Names that start with `-` or `refs/`, are `HEAD`, contain `..`, `@{`,
  spaces, control characters or other characters outside letters, digits, `.`,
  `_`, `/` and `-`, or are longer than 200 characters, are refused. So are
  names that end with `.`, and names with a part between slashes that is empty
  (a leading, trailing or doubled `/`), starts with `.` or ends with `.lock`.
- Other fields are refused. Backlog items accept this leaf; task records
  don't.

Each refresh reads the repository with four read-only git commands
(`show-ref --verify`, `cat-file -e`, `cat-file -t` and `merge-base --is-ancestor`). They
never fetch, and they run no code from the repository. They need git 2.24 or
later, for `show-ref --end-of-options`; with an older git the leaf reads
`unknown`. The reads are limited like this:

- hooks and the file-system monitor are switched off on the command line;
- every inherited `GIT_*` variable is dropped, and the system git config is
  skipped;
- git never looks for a repository above the named directory. When the path
  above the repository contains a colon, for example in the root's own path,
  the leaf reads `unknown` and no git runs;
- every transport is refused, so a partial clone can't fetch a missing
  object;
- each command has a five-second limit, and one refresh spends at most about
  five seconds in git commands in total, across all its leaves and its one
  retry. The refresh that `start` runs first has the same single limit over
  its two tries. Time spent reading artifacts doesn't count. A leaf left when
  the git time runs out reads `unknown` and is read again on the next refresh.

| What git reports | Leaf | Item |
|---|---|---|
| The branch contains the commit | `pass` | `done` |
| The branch doesn't contain it yet | `fail` | Unchanged, for example `ready` |
| The commit isn't in this clone | `fail` | Unchanged. Fetch it yourself; the backlog never fetches. |
| The SHA names a tag, tree or blob, not a commit (tags aren't peeled) | `unknown` | `unknown` with `source_unavailable` |
| No such branch, the repository can't be read, git is missing or too slow, or the refresh ran out of its git time | `unknown` | `unknown` with `source_unavailable` |

Item details show the check and its last result. They don't say which
`fail` case applies, or why a leaf is `unknown`.

For an item with an `unknown` git leaf the server log has a warning,
`Backlog git check unknown: workplace=SLUG item=KEY reason=CODE`, with the
codes of all its unknown git leaves, separated by commas. It is logged when
that set of codes changes: the first time, on a different set, and again after
the item's git leaves had all read normally in between. A restarted server logs
it once more. The codes are fixed, and the line never holds the path, ref or
SHA:

| Reason | Meaning |
|---|---|
| `show_ref_exit_N` | Git exited `N` while reading the branch: no such branch, not a repository, or git refuses it (for example `safe.directory`). |
| `cat_file_exit_N`, `merge_base_exit_N` | Git exited `N` while reading the commit or its ancestry. |
| `not_a_commit` | The SHA names a tag, tree or blob. |
| `timeout`, `budget_spent` | A git command ran out of time, or the refresh had none left. |
| `unavailable` | Git could not be started, for example it isn't installed. |
| `undecodable`, `bad_output`, `invalid` | Git's output or arguments could not be used. |
| `path_separator` | The path above the repository contains a colon. |
| `repo_unreachable` | A directory on the way to the repository is a symlink, is missing or can't be opened. |
| `root_replaced`, `repo_moved` | The registered root or the repository directory is not the one that was checked. |
| `read_failed` | Reading the repository failed in another way, for example the root is gone. |

A leaf whose item's source is unobserved, stale or degraded is `unknown` without this line.

## GitHub checks

Backlog items can check whether a pull request merged into a branch or whether
CI is green on its current head.

```json
{"kind":"pr_merged@1","repo":"owner/name","pr":1889,"base":"main"}
{"kind":"ci_green@1","repo":"owner/name","pr":1889}
```

The default `base` is `main`. Set it when the repository uses another default
branch. For a stacked PR that lands through its parent, use an `any` check
with `git_contains@1` or `person_accepted@1` as another way to finish. A branch
mismatch appears under `stuck` on the GitHub read route.

Your local feeder reads GitHub and files an `observe_source` request. CAO
evaluates the filed facts and keeps completed items done even if a later
reading changes. A wrong observation can permanently finish an item and
unblock its dependents. Apply the same care when your feeder approves an item
as when you approve it yourself. Both approvals are recorded as
`local-operator` with `advisory` trust.

Send compact JSON to `POST /backlog/workplaces/{workplace}/requests` with an
`Idempotency-Key`. The 32,768-byte request limit includes whitespace.
The server rejects unknown fields and requires strict JSON types.

| Field | Value |
|---|---|
| `source_key` | `github:owner/name`. The repository segment is at most 110 characters and uses lower-case letters, digits, dots, underscores and hyphens with exactly one slash. The owner cannot start with a dot. The name cannot be `.` or `..` |
| `source_generation` | Epoch milliseconds when the oldest GitHub read in this record began |
| `source_health` | `healthy` or `degraded`. A full `facts` record requires `healthy` |
| `facts.prs` | Up to 80 PRs. Each has a unique `pr` number from 1 through 9,999,999, a `state` of `open`, `closed` or `merged`, a `base` containing the first 16 lower-case hex digits of the SHA-256 of its target branch name, and a `head` containing the full 40-character lower-case commit SHA |
| `facts.issues` | Up to 40 issues. Each has a unique `issue` number from 1 through 9,999,999 and a `state` of `open` or `closed` |
| `ci` | Optional PR field for the stated head. Omitting it leaves the CI facts unavailable, so an item that still needs them reads `unknown / source_unavailable` |
| `review_at`, `comment_at` | Optional PR fields for the last outside review or comment, in epoch milliseconds or null. Issues only have `comment_at`. Exclude bots and the workplace's own account |
| `changes_requested_at` | Optional PR field: when the newest request for changes that still stands on the stated head was made, in epoch milliseconds or null. Leave it out once a newer commit or the reviewer answered it, and when you can't tell. A wake needs it to know that [a review came back](#work-that-comes-back) |
| `ours` | Optional PR field: `false` when this PR is somebody else's, such as one of another project that you only wait for. Then a failed check or a request for changes there wakes nobody, and neither does an item that asks to fix its CI. [Its close](#work-that-comes-back) still does for an item whose own check waits for it. Leaving it out counts as `true` |

Omit either list if you read none of its entries. A full record replaces both
lists. When the contents are unchanged, send `unchanged_since` with the
generation of the last applied full record in place of `facts`. After a
rejection, resend the full facts.

Every observation on a `github:` key needs a later generation and may be at
most 60 seconds ahead when received. A reading beyond that limit is rejected
as `stale_generation`. If the last stored generation is more
than 60 seconds ahead of the current clock, a new reading can replace it.
Facts expire after one hour, measured from the reading time or receipt time,
whichever came first. Facts observed more than 60 seconds ahead of the current
clock are unusable. A plain observation without either fact field leaves
stored facts unconfirmed and returns the source to the ordinary ten-minute
freshness limit.

| `ci` | Meaning | Check result |
|---|---|---|
| `green` | Every required check succeeded, with no failing or running checks | `pass` |
| `red` | At least one failing check is specific to this PR | `fail` |
| `red_shared` | Every failing check is also failing outside the PR | `unknown` |
| `pending` | At least one check is running and none has failed | `unknown` |
| `incomplete` | A required check did not run and no checks are failing or running | `fail` |

An open PR is undecided for `pr_merged@1`. A closed PR or a PR merged into
another branch fails it. With usable GitHub facts and no other blocker, an
approved item whose check has no `artifact_present@1` leaf waits while its
GitHub leaf still needs to pass. The reason is `ci_repo_wide` when an open
PR has a shared CI failure and no open PR in the item's check has a failure
of its own. Otherwise the reason is `github_pending`. An
`all` check can ask for your acceptance after the PR merges. If the feeder
stops, the next refresh after expiry shows `unknown / source_unavailable`.
The workplace status counts the source as degraded. Running attempts stay
attached while source health blocks the item. The next healthy record
restores evaluation. You can include `person_accepted@1` in an `any` check
before approving the item, then use `cao backlog accept` to finish by hand.

On a binary that predates GitHub checks, open items using either check read
`unknown / invalid_check`, and pending fact requests are rejected as
`invalid_intent`. A binary that doesn't know `changes_requested_at` and
`ours` rejects a record that has one of them, so update CAO before the feeder. If you go back to
such a binary, stop sending them. The facts stored before stay readable for it. A binary that predates GitHub waits rejects queued GitHub
holds as `invalid_intent`. It keeps already applied holds until their return
time or a release. Holds on `user` still require a release.

The operator files facts directly on loopback. Requests carrying `caller_id`
get 403. Identity-provider installations allow scoped reads and refuse fact
writes. A local process can omit `caller_id` and act as the operator. The MCP
tool refuses `observe_source`. Keep GitHub text out of observations and use
your own item titles.

`GET /backlog/workplaces/{workplace}/github` returns three fields.

- `repos` uses `owner/name` keys. Each entry shows `facts`, `source_generation`,
  `source_health`, `facts_generation`, `confirmed_generation`, `age_ms` and
  `usable`. Age is measured from the current confirmed observation, or the
  original full record when unconfirmed.
- `wanted` uses `owner/name` keys with sorted `prs` and `issues` lists. It
  names the PRs checked and the PRs and issues actively waited on by approved
  open items, including refs from holds filed by a conductor or worker.
- `stuck` lists each affected item and PR once as `{key, repo, pr}`. These
  entries have a current reading for a PR that closed or merged and a check
  that still needs to pass.

List the repositories your feeder may read in the feeder's own
configuration, and filter `wanted` against that list before any GitHub
request. CAO does not check this list.

A fix-CI item lets a worker investigate a pull request's CI failure. Add a
report leaf for the worker's own file.

```json
{"any":[{"kind":"ci_green@1","repo":"owner/name","pr":1889},{"all":[{"kind":"artifact_present@1","path":"reports/pr-1889.md"},{"kind":"ci_green@1","repo":"owner/name","pr":1889}]}]}
```

The task gets the report check. The backlog item finishes when CI is green,
even before a report arrives. Use a separate report path for each item. When a
feeder marks a check as shared, a PR-specific failure in that same check job
may stay hidden until the shared failure clears. With current facts, a worker
item is ready when an open PR's CI reads `red` or `incomplete`. Shared failures
read `waiting / ci_repo_wide` when no open PR in the item's check has a failure
of its own. Running CI and finished PRs with non-green CI read
`waiting / github_pending` under the same condition. An item with a CI leaf
waits as a whole. File separate work in a separate item.

### File a single reading

Run this example with your existing `gh` login and a local CAO server. Replace
the repository, PR number and workplace. It reports a clear CI failure as
`red` and otherwise leaves CI out. Each record replaces the repository’s
previous one. To track several PRs, put them all in one `facts.prs` list and
run one job for the repository.

```bash
observation=$(python3 - owner/name 1889 <<'PY'
import hashlib
import json
import subprocess
import sys
import time
from urllib.parse import urlsplit

repo, number = sys.argv[1:]
repo = repo.lower()
generation = time.time_ns() // 1_000_000
pr = json.loads(subprocess.check_output([
    "gh", "pr", "view", number, "--repo", repo, "--json",
    "number,state,baseRefName,headRefOid,url,statusCheckRollup",
]))
observation = {
    "kind": "observe_source",
    "source_key": f"github:{repo}",
    "source_generation": generation,
    "source_health": "healthy",
}
observed_repo = "/".join(urlsplit(pr["url"]).path.split("/")[1:3])
if observed_repo.lower() != repo:
    print(f"GitHub returned a different repository for {repo}", file=sys.stderr)
    observation["source_health"] = "degraded"
else:
    fact = {
        "pr": pr["number"],
        "state": pr["state"].lower(),
        "base": hashlib.sha256(pr["baseRefName"].encode()).hexdigest()[:16],
        "head": pr["headRefOid"],
    }
    if any(
        check.get("conclusion") == "FAILURE" or check.get("state") == "FAILURE"
        for check in pr["statusCheckRollup"] or []
    ):
        fact["ci"] = "red"
    observation["facts"] = {"prs": [fact]}
print(json.dumps(observation, separators=(",", ":")))
PY
) &&
curl --fail-with-body -sS "http://localhost:${CAO_API_PORT:-9889}/backlog/workplaces/demo/requests" \
  -H "Idempotency-Key: $(python3 -c 'from uuid import uuid4; print(uuid4().hex)')" \
  -H 'Content-Type: application/json' --data-binary "$observation"
```

Check the returned request ID at `GET /backlog/workplaces/demo/requests/{request_id}`
after the next refresh. An applied record can make a matching merge check done
during that refresh.

## Projection rules

The first matching rule wins.

| Condition | State |
|---|---|
| Already final | Preserve the previous final state and timestamps. |
| Cancel applied in the current batch | `cancelled` |
| Approved, valid frozen check passes | `done` |
| An approved item's frozen specification is invalid | `unknown` |
| Required facts or source health are unavailable | `unknown` |
| A prerequisite has yet to reach `done` | `queued` with `dependency_pending` |
| The item is parked | `queued` with `parked` |
| An active structured hold exists | `waiting` on the hold |
| An otherwise eligible item awaits approval | `waiting` for approval |
| An open PR's unpassed CI leaf reads `red_shared`, with no open PR's CI reading `red` or `incomplete` | `waiting` with `ci_repo_wide` |
| An approved item has a GitHub leaf that still needs to pass and its check contains no worker artifact | `waiting` with `github_pending` |
| A CI leaf still needs to pass, with no open PR's CI reading `red` or `incomplete` | `waiting` with `github_pending` |
| All eligibility blockers have cleared | `ready` |

The same batch evaluates all final latches before dependencies and referenced
holds. A verified check can complete an item while a dependency or hold still
blocks eligibility. An independently verified branch can satisfy an `any`
check. A missing artifact in a healthy root is a verified negative, and an
unreadable, replaced, or unsafe source produces unknown. Unknown blocks
readiness when the check still lacks authoritative completion. An open
unapproved item lists `approval_required` in `blockers` even when source
health, a dependency, parking, or a hold supplies the primary rule.

Use `depend KEY DEPENDENCY_KEY` and `undepend KEY DEPENDENCY_KEY` to edit the
dependency graph. The server rejects cycles and unknown keys at application.
A hold takes `--waiting-on WHO --on REF --ask TEXT`. An `item:KEY` reference
clears when that item is done. With `--on none` or a GitHub wait reference, a
hold returns after seven days by default or the supplied `--return-days`.
A hold filed with `--waiting-on user` keeps blocking after its return time, and item
details show it with `overdue: true`. Other returned holds stop blocking and
suggest a recheck when dependencies, remaining holds, and source health allow
it. The filer or local operator can run `release KEY HOLD_REQUEST_ID`. With wakes active,
an explicit release of a hold on `user` requires the local operator. Group approval
freezes the current group members' open, unapproved checks as one operation.

Use these references to wait on confirmed [GitHub facts](#github-checks).
Use lower-case repository names and positive numbers without leading zeros.

| Reference | When it clears |
|---|---|
| `pr:owner/name:N:merged` | A reading taken at or after filing shows the PR merged or closed unmerged. To require a merge, depend on an item with a `pr_merged@1` check. |
| `pr:owner/name:N:review` | An outside review arrives after filing the hold. |
| `pr:owner/name:N:comment` | An outside comment arrives after filing the hold. |
| `issue:owner/name:N:comment` | An outside comment arrives after filing the hold. |
| `issue:owner/name:N:closed` | A reading taken at or after filing shows the issue closed. |

Any outside reviewer or commenter can clear the wait. A hold on `user` can
wait for a merge or closure and refuses review and comment references. Item
details show the reference as `ref`. Once the wait clears, it stays cleared
if the PR or issue reopens or the facts expire. Dismissing a review leaves
its cleared hold closed. Deleting a comment leaves its cleared hold closed.
A review or comment timestamp can clear a hold once that time arrives.
Timestamps more than 60 seconds later than the latest reading cannot clear a hold.

A hold can't name a git ref yet: `git:REPO:REF` references are a planned
follow-up. To wait until a commit is on a branch, add a helper item whose
check is a `git_contains@1` leaf (see [Git checks](#git-checks)), approve it,
and hold the waiting item with `--on item:HELPER_KEY`. The hold clears when
the helper item is done, which is when the branch contains the commit.

Run `cao backlog park KEY --workplace SLUG --reason TEXT` to keep an open
item queued after its prerequisites finish. Item details show its reason
and include `parked` among its blockers. The reason is limited to 160
characters and stays out of event payloads. Run
`cao backlog unpark KEY --workplace SLUG` to restore the normal eligibility
rules. An approved frozen check can still complete a parked item.

A ready episode has a persisted ID and `ready_since` timestamp. A short,
health-only outage keeps both fields for up to ten minutes while the state
is unknown. Recovery with the same eligibility resumes the episode. A final
latch, material blocker, or longer outage ends it.

## Authorization and roots

Read operations require any CAO read, write, or admin scope when auth is
enabled. Mutations require write or admin scope. Root registration,
item and group approval, acceptance, source observations, and add or propose
requests with a `source_key` are local operator actions. They use the server's
direct loopback surface with auth off or a standalone shared bearer and
record advisory trust. Use a direct local connection without a reverse proxy
or tunnel. An SSH port forward can appear to the server as an ordinary
loopback connection. Same-host callers can exercise the installation's
advisory privileges. The CLI refuses mutations from inside a CAO terminal.
With auth off or a standalone shared bearer, reads and every other backlog
request need the same direct connection: a loopback client, a `localhost`,
`127.0.0.1` or `::1` host, and no `Forwarded`, `X-Real-IP`,
`X-Original-Forwarded-For` or `X-Forwarded-*` header. Anything else gets 403.
The shared `GET /needs-you` answers such a request without the backlog's rows.

IdP callers can read, refresh, and submit ordinary requests within their
installation scopes. For recorded intent the server derives an opaque actor
from the verified issuer and subject. A verified human channel for trusted
approval and acceptance is a later capability.

Registration pins an absolute directory and its filesystem identity. Only
relative file and repository checks below that root are supported. The server
rejects symlink traversal during evidence reads and checks only regular files
up to 64 MiB. Protect the registered root and the files and repositories
your checks trust.

## Replay and source health

A feeder or script posts directly to
`POST /backlog/workplaces/{workplace}/requests` with an `Idempotency-Key`
header. Keep `CAO_TERMINAL_ID` intact when running a feeder or script. The CLI
guard is for interactive operator commands.

Use a deterministic key for each imported source row and observation.
The header value is 1 to 128 characters from `A-Z`, `a-z`, `0-9`, `.`, `_`,
`:`, `/` and `-`. Any other value gets 422.
A retry with the same principal and normalized intent returns its original
receipt. Reusing a key for different intent produces HTTP 409. Add all items
before submitting dependency and initial approval requests, and use stable
keys for that initial approval snapshot. Requests, outcomes, and local
history remain available across restarts and have no automatic prune.

For imported items, supply a `source_key` on add or propose. A source
observation sends `kind=observe_source`, `source_key`, a positive increasing
`source_generation`, and `source_health=healthy|degraded`. Report degraded
and wait for its applied receipt before changing markers. Validate feeder
inputs, publish or remove contained markers atomically, then report a
healthy generation. Use a stable relative marker path in the frozen check.
Unobserved, stale, and degraded sources block readiness. Observations expire
after ten minutes. Confirmed [GitHub facts](#github-checks) expire after one hour.
Completion remains final if a source subsequently degrades.

### Request bodies

Send a JSON object with a `kind` and the fields in the table. The workplace
slug goes in the path, and `Idempotency-Key` goes in the header. The server
limits each JSON body to 32 KiB and derives the actor, channel and trust.

| Kind | Required fields | Optional fields |
|---|---|---|
| `add`, `propose` | `key`, `title` | `group`, `priority` (−100 to 100), `weight` (`light` or `heavy`), `check`, `source_key` |
| `approve` | Exactly one of `key` or `group` | |
| `set_check` | `key`, `check` | |
| `cancel`, `unpark` | `key` | |
| `depend`, `undepend` | `key`, `dependency_key` | |
| `prioritise` | `key`, `priority` | |
| `set_weight` | `key`, `weight` | |
| `park` | `key`, `reason` (up to 160 characters) | |
| `hold` | `key`, `who`, `on` (`item:KEY`, `none`, PR or issue reference), `ask` | `return_days` (1 to 365, for `none` or a GitHub reference) |
| `release` | `key`, `hold_id` (the hold's request ID) | |
| `observe_source` | `source_key`, `source_generation`, `source_health` | `facts` or `unchanged_since` for [GitHub checks](#github-checks) |

The `check` field is a versioned check object, as shown in the walkthrough.
The `weight` CLI command sends `set_weight`, and the `hold --waiting-on`
option supplies `who`. The dedicated acceptance route takes `check_hash`
in its body and also requires `Idempotency-Key`. Workplace registration takes
`slug` and an absolute `root` directory.


## Receipts and recovery

List and history use cursor pages of up to 200 rows. An item view reports the
first 200 blockers in each category and the full counts. Status and refresh
receipts include the current server-instance ID, and workplace status
includes the last committed refresh ID, duration, state counts, and source
health totals. Manual refresh waits up to five seconds for an in-flight pass.
A wait timeout or stale refresh returns HTTP 409. The server discards a stale plan before making any projection writes.

Backlog history commits with its mutation. With events enabled, the same
transaction also writes bounded, metadata-only `backlog.*` entries to the
event journal. The effective event setting is sampled for each transaction
and the journal follows its own retention. Backlog events omit request
prose, raw facts, artifact paths, and acceptance identities.

## External attempts

External attempts record work that CAO does not run itself, such as a worker
that a feeder can see. They are off by default. Set
`"attempts": {"enabled": true}` inside the `backlog` block and restart the
server. Attempts need an effective backlog, which means both `backlog.enabled`
and `tasks.enabled` must be true. `backlog.attempts.external_ttl_seconds`
defaults to 900 and must be an integer from 60 to 86400. Any other value makes
`GET /backlog/status` report `"attempts": "invalid_settings"`, and the server
then behaves exactly as with attempts off.

With attempts active, an item that has a live attempt reads `working /
attempt_external`. If the attempt lapses, the item reads `unknown /
attempt_stale`. It never reads `ready` while a live attempt exists. The attempt
rule comes after source health and before dependencies, parking, holds and
approval. Each of those still appears in the item's `blockers`, after the
attempt rule. Checked completion and cancellation still come first. A final
item closes its live attempt as `item_final`. A live attempt ends the ready
episode. When the attempt closes without completing the item, the item starts
a new episode.

A feeder reports each worker with an `observe_attempt` request. The body
carries `key`, `source_key`, `source_generation`, `external_ref` and
`observation`, which is `open` or `closed`. `external_ref` is the worker's ID
at the source. Like an item key, it is 1 to 128 characters from `A-Z`, `a-z`,
`0-9`, `.`, `_`, `:`, `/` and `-`, with no empty, `.` or `..` part between
slashes. Any other value gets 422. The request applies only when the
source's current generation equals `source_generation` (otherwise
`stale_generation`). That generation must also be healthy (otherwise
`source_degraded`). This check reads the recorded health only, not the age of
the observation.

- `open` renews the item's live attempt for the same source and reference.
  Renewing sets `expires_at` to the time received plus the TTL. If the item has
  any other live attempt, or the same source and reference are live on
  another item, the request is rejected as `attempt_live`. To move a worker
  to a new item, send `closed` for its old item first. Otherwise it opens a
  new attempt.
- `closed` closes the matching attempt as `external_closed`. With no matching
  attempt, the request is rejected as `unknown_attempt`.

An active attempt turns `stale` when its TTL passes or its source becomes
unavailable. A source becomes unavailable 10 minutes after its last
`observe_source` (one hour for a source with confirmed GitHub facts), so an
attempt also goes stale then, whatever `external_ttl_seconds` says. A source
is also unavailable while its latest observation is `degraded`, so reporting
`degraded` makes its active attempts stale at the next refresh. A TTL longer
than the source's limit lasts only while the feeder keeps posting new source
generations. Once stale, an attempt changes only through a renewal or a
close. Derive the
`Idempotency-Key` from `["observe_attempt", source_key, external_ref,
source_generation, observation]`, so a retry never appends twice. The list
itself is not a valid header value, so send a digest of it, such as its
SHA-256 in hex (64 characters). On each
healthy generation, re-observe every worker that is still running, and send
`closed` for each worker that has gone. A feeder that stops leaves its
attempts stale, and their items read `unknown`.

The operator's escape hatch is `close_attempt`, with `key` and `attempt_id`:

```sh
cao backlog attempts KEY --workplace SLUG
cao backlog close-attempt KEY ATTEMPT_ID --workplace SLUG
```

It closes any live attempt as `operator_closed`: reserved, unverified, stale or
delivered, and also an active external one. A task attempt starts `reserved`
and becomes `active` once its task is assigned, and its item reads
`working / attempt_reserved` or `working / attempt_active` (see
[Starting work](#starting-work)). A wedged feeder may keep renewing, so stop
or fix the feeder as well. If the worker is really still there, the feeder's next `open`
starts a new attempt. It refuses a closed attempt (`attempt_closed`), an ID
from another item (`unknown_attempt`), a final item (`item_final`), and an
active task attempt (`attempt_active`).

`observe_attempt` and `close_attempt` are for the local operator only. An IdP
caller, or any request that carries `caller_id`, gets 403 and no row is
written. In an IdP installation, attempts are `read_only`: reads work, and
every attempt write returns 403. Close live attempts before you switch a home
from local to IdP auth, either with `close-attempt` or by letting each feeder
send `closed`. You can also run with attempts off. Otherwise those attempts
age to `stale` and their items read `unknown`.

Attempt events (`backlog.attempt_observed`, `backlog.attempt_stale` and
`backlog.attempt_closed`) carry the attempt ID, a digest of the reference, the
generation, the expiry and the close reason. They never carry the reference
itself, the source key, terminal IDs or item keys.

## Conductor

Task-linked attempts are started by the workplace's conductor, the terminal you
run the backlog from. CAO doesn't guess which terminal that is. You bind it,
from your own shell (inside a CAO terminal, `set` and `clear` are refused):

```sh
cao conductor backlog set cao-conductor --workplace SLUG   # by session name
cao conductor backlog set TERMINAL_ID --workplace SLUG     # by terminal id
cao conductor backlog set --workplace SLUG                 # pick from a list
cao conductor backlog --workplace SLUG                     # show the binding
cao conductor backlog clear --workplace SLUG
```

A session name resolves to that session's root terminal: the newest open launch
of a terminal that you started yourself (`cao launch` or the Web UI's Add Agent
button), not one that an agent created. The `cao-` prefix is optional. If the
session has no such terminal, `set` exits 3 and lists the session's terminals
with the reason each one is not a root. If it has more than one, `set` exits 4
and lists them; pass a terminal id instead. A terminal id with no live launch
exits 5. Any other failure exits 1. With no target in an interactive terminal,
`set` lists up to 50 live root terminals, marks the ones under the workplace
root with `*`, and sends only the terminal id you pick.

`set` records the exact launch. The binding applies at the next refresh, and
`cao backlog refresh --workplace SLUG` applies it at once. Binding the same
launch again is applied with `unchanged: true` and changes nothing. If the
launch has ended by then, the request is rejected as `launch_not_live`.
Changing the conductor closes the old conductor's reserved attempts as
`conductor_changed`. The show form reads `conductor` as `unbound`, `live`,
`ended` or `missing`. A binding whose conductor has ended or gone is never
rebound automatically. With wakes active, `cao backlog needs-you` reports a
workplace without a live binding when it has open work beyond drafts and parked items.
Workplace status gives the recovery
command in `wake.conductor_action`, and the server logs a warning when it
records a lost binding. Run `set` again after you relaunch the conductor. The show form
also lists `untagged_workers` (live terminals the conductor started that no
attempt names, up to 50) and `orphan_tasks`: the number of `draft` or `ready`
tasks the bound conductor owns in the workplace root that no attempt references.
They are left by a start that failed between creating the task and linking it,
for example when approval failed; the backlog never writes a task after it
creates one, so cancel them with `cao task cancel`.

The binding is advisory. CAO identifies the conductor from the `caller_id` its
terminal sends, which prevents an honest agent from acting for the wrong
workplace but does not stop a local process from claiming to be the
conductor. It is not a security boundary. In an IdP installation `start`
returns 403, because CAO cannot attribute agents there.

## Starting work

The bound conductor starts work on a `ready` item with
`POST WPATH/items/{item_id}/start?caller_id=TERMINAL_ID` and a body of
`{"expected_output": "..."}` (1 to 2000 characters) plus an `Idempotency-Key`.
CAO then:

1. reserves an attempt for the item, which reads `working / attempt_reserved`;
2. creates and approves a task whose check keeps only the artifact leaves of
   the item's check (an item whose check has no artifact leaf, such as a git-
   or person-only one, is refused as `no_worker_check`);
3. links the task to the attempt and returns 201 with the attempt, the
   `task_id`, `reserved_until` and `next`, the `assign(task_id=...)` call to
   make.

`assign` does not pass the task ID to the worker, so put the `task_id` in the
`assign` message. The worker reports `reported_done` with `task_report_status`,
which runs the task's check; see the [task walkthrough](tasks.md#walkthrough).
Each refresh then follows the task, as listed below.

The reservation lasts `backlog.attempts.reservation_seconds` (default 900).
Assigning the task to a worker before it ends makes the attempt `active`;
otherwise it closes as `reservation_expired` and the item is ready again. A
retry with the same key returns 200 with the same attempt, unless the attempt
closed before it had a task: then the retry answers 409 with the attempt's close
reason as `reason`. `start` refuses with 409 and records the refusal, checking
in this order:

- `conductor_changed`: the binding moved, or its conductor is no longer live,
  between the caller check and the reservation;
- `attempt_live`: the item already has a live attempt, which is in the body;
- `item_not_ready`;
- `no_worker_check`: the item's check has no artifact leaf;
- `heavy_capacity`: `backlog.max_heavy` live heavy attempts per workplace
  (default 2) are already open.

A caller that isn't the bound conductor's current launch gets 403, and no row
is written. Two 409s are retryable and record nothing: `busy` (the workplace
stayed busy through one retry) and `in_progress` (a same-key replay waited 10
seconds for the first call to link its task). A task the task service refuses,
at creation or approval, closes the attempt as `task_refused`. If a refresh
closes the attempt while its task is being created, for example as
`reservation_expired`, the start answers 409 with that close reason and the task
it created is left unlinked.

While the attempt is open, each refresh follows the task and its worker:

- the worker proven gone closes the attempt as `launch_ended`. For a verified
  launch that means the launch is over and its terminal row is gone; for an
  unverified one, that the terminal row is gone. A launch that is over while
  its terminal row is kept reads `unverified / launch_ended_row_kept`, and a
  terminal row gone while the verified launch is still open reads
  `unverified / launch_missing`. A launch CAO can't verify reads `unverified`
  with a `launch_*` status reason until the worker is gone;
- a task that is held or cancelled reads `unverified` until the worker is
  gone, then closes as `task_held` or `task_cancelled`;
- a task released back to the queue closes as `task_released`;
- a done task makes the attempt `delivered` (`task_done`), and the item reads
  `waiting / attempt_delivered`. If the item's check passes and has no person
  leaf, the item latches `done` at the next refresh. If the check has a person
  leaf, it waits for `cao backlog accept KEY`;
- a final item closes the attempt as `item_final`.

An item never has two live attempts. When a closed attempt's task is assigned
again later, the backlog adopts that assignment as a new attempt; if the item
already has another live attempt, the item reads `attempt_conflict` until one
of them is closed.

Some reasons cover more than one case:

| Reason | Covers |
|---|---|
| `launch_ended` (close) | a verified launch that is over with its terminal row gone, and an unverified launch whose terminal row is gone, ended or not |
| `launch_missing` (status) | an unverified launch with no launch record for its id, and a verified launch still open whose terminal row is gone |
| `task_missing` (status) | no task row, and a task in a state the reconcile doesn't expect, such as `draft` or `waiting` |

### Turning attempts off, and rolling back

With attempts off, the server creates no attempt tables or routes, and the CLI
shows neither `attempts`, `close-attempt` nor the `cao conductor` group.
Pending binding requests stay pending until attempts are on again. At startup, the server
re-projects any `working` or `attempt_*` item without the attempt rule before it
serves anything. If that pass fails, startup fails with `backlog attempts
re-projection failed`. Fix the cause, or turn attempts back on. Live attempt
rows are kept. Pending attempt requests stay pending, and they apply in
sequence when attempts are turned back on. They apply after any requests
that were applied while attempts were off, even ones received later. An old
`open` that still applies keeps its `expires_at` of time received plus the
TTL. If that time has passed, the attempt lands as `stale`.

To roll back to a binary without attempts:

1. Set `backlog.attempts.enabled` to false and restart. The startup pass
   re-projects every attempt state. This step is required, because an older
   binary can't refresh a workplace that still holds a `working` projection.
   Keep `backlog.enabled` and `tasks.enabled` true for this restart: the
   startup pass runs only while the backlog is effective. Turning the whole
   backlog off instead leaves the `working` rows in place.
2. Optionally, install the older binary. It ignores the extra tables and the
   `backlog_component_schema` row. It rejects each pending attempt request
   once as `invalid_intent`, which is harmless because feeders re-observe.
   Attempt requests stay pending while attempts are off, so to keep them, let
   them apply before step 1: with attempts still on, run
   `cao backlog refresh --workplace SLUG` and check each one with
   `cao backlog request REQUEST_ID --workplace SLUG`, using the `request_id`
   from its receipt, until none is pending.

The attempt schema has its own component version, so `backlog_schema.version`
stays at 1. A binary that meets a newer component version checks only its own
objects and leaves the version as it is.

## Agents and MCP

With attempts on, you can also let agents file backlog requests and give them
four MCP tools. Add `backlog.mcp.enabled` and restart the server:

```json
{"backlog": {"enabled": true, "attempts": {"enabled": true}, "mcp": {"enabled": true}},
 "tasks": {"enabled": true}}
```

Only the exact value `true` turns it on. The backlog server honours it only
while attempts are effective in a local installation. While it is on,
`GET /backlog/status` reports `"agents": "effective"`.

With attempts effective and the flag off, a request or accept that carries
`caller_id`, even an empty one, gets 403 `backlog agent requests are off` and
writes nothing. The server never records an agent's request as yours. With
attempts off or read-only, regular requests ignore `caller_id`. GitHub fact
requests with `caller_id` get 403 in every mode.

The MCP server registers the backlog tools when the backlog and attempts are
effective and the flag is `true`. It can't tell whether the installation uses
an identity provider. So with an identity provider and the flag on, the tools
are registered, and the backlog server refuses them: attempts are read-only
there, `backlog_request` refuses because the status reports no `agents`, and
`backlog_start` gets 403. A request filed there with `caller_id` is recorded
as the identity provider's caller, and `caller_id` is ignored.

An agent files a request with `POST WPATH/requests?caller_id=TERMINAL_ID`. The
server resolves the caller's current launch and its role, and records the
request as `launch:<launch id>`:

- **conductor**: the bound conductor's current launch, while the binding is
  `live`;
- **worker**: a launch that descends from the conductor's launch through
  recorded spawn parents, at most 8 hops. A missing or pruned edge doesn't
  count.

Any other caller, an unbound workplace, or a binding that isn't `live` gets
403, and nothing is written.

| Role | Kinds | Checked when the request applies |
|---|---|---|
| Conductor | `add`, `propose` | nothing |
| Conductor | `set_check` | the item is a draft, and this launch created it |
| Conductor | `depend`, `hold`, `park` | no additional ownership check |
| Conductor | `release` | only holds this launch filed. With wakes in `on` or `dry_run`, holds on `user` require the local operator. A disallowed release gives `hold_refused` |
| Conductor | `undepend`, `unpark`, `prioritise` | this launch created the item |
| Worker | `propose` | nothing |
| Worker | `hold` | only on the item whose live attempt names the worker's launch |
| Worker | `release` | only holds this launch filed. With wakes in `on` or `dry_run`, holds on `user` require the local operator. A disallowed release gives `hold_refused` |

A kind outside the caller's role gets 403 and writes nothing. That includes
`approve`, `accept`, `cancel`, `set_weight`, `observe_source`,
`observe_attempt`, `close_attempt`, an `add` with a `source_key`, the
conductor routes, registering a workplace and `refresh`, which stay yours alone. A request that fails its check when
it applies is rejected as `not_own_item`. After a conductor relaunch, the items
its earlier launch created count as yours, so the new launch can't unpark or
undepend them. The conductor parks an item instead of cancelling it.

**Group inheritance.** When the bound conductor's own `add` names a group you
approved, and its check is valid, the item is approved as the add applies. It
takes your group approval's actor and trust, and its history records `approved`
with `via: "inherited"`. A `propose`, any worker request, and an add from a
launch that is no longer the bound conductor create a draft, as before. Only
adds applied after the flag is on inherit. A bind or clear that is still
pending counts as no bound conductor for the requests after it in the same
refresh, so an add filed after a clear stays a draft and a hold filed after it
is checked as a worker's.

**MCP tools.** With the backlog effective, attempts effective and
`backlog.mcp.enabled` true, `cao-mcp-server` registers:

| Tool | Does |
|---|---|
| `backlog_list(workplace, state="ready", after=None)` | Lists items in one state, 100 per page, as `{"ok": true, "items": [...], "next_cursor": ...}`. Pass `next_cursor` as `after` for the next page |
| `backlog_get(workplace, key)` | Shows one item by its exact key, with its live attempt |
| `backlog_request(workplace, kind, key, ..., request_key=None)` | Files a request. It refuses a kind outside the table above before any HTTP call, and it refuses when the server doesn't report `"agents": "effective"` |
| `backlog_start(workplace, key, expected_output, request_key=None)` | Starts an item as the bound conductor and returns `task_id` and `next`, the `assign(task_id=...)` call to make. On `attempt_live` it returns the live attempt's `attempt_id` and `task_id`: this may be your own earlier start, so check `backlog_get` |

**Every agent whose profile allows `@cao-mcp-server` sees these tools,
workers included.** The MCP server can't tell which pane is the conductor, and
allowlists work per MCP server, not per tool. The backlog server enforces the
roles: a worker's `backlog_start`, or a kind outside its role, gets 403 with
nothing written. No tool approves, accepts, binds, observes, closes an attempt,
cancels, changes weight or marks anything done.

Each tool sends its terminal's `CAO_TERMINAL_ID` as `caller_id`. Pass
`request_key` to retry with the same idempotency key; without one, each call
uses a new random key. A `backlog_start` retried after a timeout then meets
`attempt_live`, whose body carries the task id. The MCP server reads the
setting when it starts and the backlog server when it starts, so restart both
after a change. Until then, tools on a server with attempts off answer 404, and
`backlog_request` on a server with the flag off refuses before it posts.

Agent attribution is advisory, like the conductor binding. A local process can
omit `caller_id` and act as you, or present another terminal's id. The role
table stops an honest agent that follows a wrong plan from undoing your
blockers through a sanctioned tool; it is not a security boundary. Real agent
identity waits for per-agent tokens.

See the [route table](api.md#manual-backlog-opt-in) and
[settings reference](configuration.md#backlog-backlog).

## Wakes

A wake is a short note to the bound conductor that ready work is waiting, or that a
pull request [came back](#work-that-comes-back). There are two modes, and wakes are off by default:

- **`dry_run`**: CAO decides, on every refresh, which ready items it would wake
  the conductor about and records that decision. It hands over nothing.
- **`on`**: when a Claude Code conductor ends a turn, a small program asks CAO
  for ready work and keeps the conductor going with it. See
  [Handing work to the conductor](#handing-work-to-the-conductor).

With `backlog.wake.message` on as well, `on` also sends an idle conductor a
message. See [Waking an idle conductor](#waking-an-idle-conductor). Without it,
no mode sends an inbox message or types into a terminal.

Wakes need effective attempts. Add a `wake` block to the `backlog` block and
restart the server:

```json
{"backlog": {"enabled": true, "attempts": {"enabled": true},
             "wake": {"mode": "dry_run"}},
 "tasks": {"enabled": true}}
```

`GET /backlog/status` then reports `"wake": "dry_run"`. Without the block, or
with `"mode": "off"`, status has no `wake` key, the wake routes and the
`cao backlog wakes`, `cao backlog needs-you`, and `cao backlog answer` commands
don't exist, items have no `late` field, and no wake table is created.
`"mode": "on"` also needs `backlog.mcp.enabled`, because a wake asks the
conductor to use `backlog_start`. Without it, status reports
`"wake": "unavailable"` with `"wake_reason": "mcp_off"`. With attempts not
effective the reason is `attempts_not_effective`. An unavailable mode behaves
as off.

| Setting | Default | Allowed | Used |
|---|---|---|---|
| `backlog.wake.mode` | absent = off | `"off"`, `"dry_run"`, `"on"` | now |
| `backlog.wake.max_per_episode` | 3 | integer 1–10 | now |
| `backlog.wake.spacing_seconds` | 1800 | integer 60–86400 | now |
| `backlog.wake.min_interval_seconds` | 300 | integer 60–3600 | now |
| `backlog.wake.max_items` | 3 | integer 1–10 | now |
| `backlog.wake.late_ready_hours` | 6 | integer 1–168 | now |
| `backlog.wake.message` | absent = false | `true`, `false` | now, in `on` |
| `backlog.wake.needs_you_feed` | absent = false | `true`, `false` | now |
| `backlog.max_heavy` | 2 | integer 0–16 | shared with attempts |

With a mode of `dry_run` or `on`, every key in the table is checked, also
one that has no effect in that mode. An integer must be a JSON integer, not
`true` or `false`, and a boolean must be exactly `true` or `false`. A bad
value, an unknown mode, or a `wake` value that isn't an object (such as
`"wake": "dry_run"`) makes status report `"wake": "invalid_settings"`, and the
server behaves as with wakes off. While the mode is absent or `"off"`, the
other values aren't checked. A key CAO doesn't know is ignored, so check the
spelling of each key. The keys don't appear in `cao config list`.

### The wake rule

Each item with an open or suspended ready episode, an active hold, or a pull request that
[came back](#work-that-comes-back) gets one decision, the first gate it fails, in this order:

1. `not_ready`: the item isn't `ready`.
2. `attempt_live`: it has a live attempt.
3. `no_worker_check`: its check can't be run by a worker. `not_ours`: it asks to fix CI only on pull
   requests that the feeder sent with `"ours": false`.
4. `source_unavailable`: its source isn't available.
5. `projection_stale`: the projection is 10 minutes old or more.
6. `heavy_capacity`: a heavy item, and the workplace has no heavy slot left
   after the live heavy attempts and the heavy items already picked.
7. `episode_cap`: it has had `max_per_episode` wakes in this ready episode, and no reminder is due. Or
   it became ready because its pull request closed, and [that event](#work-that-comes-back) tells it.
8. `spacing`: its last wake was less than `spacing_seconds` ago.

An item that passes every gate reads `would_wake`. CAO picks up to `max_items`
of them, highest priority first, then longest ready, then by key. An item that has had
`max_per_episode` wakes gets reminders for as long as it stays ready. As a rule, one wake in
24 hours has them. It's due 24 hours after an item's last wake and names the items that had their
wakes, also more than `max_items` and also one that was told an hour ago. They come after the other
items, as far as the line has room, and the longest unnamed comes first. So many new items can keep
a reminder out. When a pull request with an old event gets a new one on that day, a second wake with
reminders can follow soon. Two
workplace gates can hold back the whole wake: `conductor_unbound` (only for
`on`) and `conductor_spacing`, when the last wake for the workplace was less
than `min_interval_seconds` ago. [Messages](#waking-an-idle-conductor) have three
more of their own. In `on` that interval counts per workplace and conductor
launch, so a newly bound conductor doesn't wait for the last one's, and a conductor
of two workplaces can get a wake from each. A last wake time later than now, which happens
when the clock steps back, counts as elapsed for spacing, the interval and the 24 hours.
The wake it allows stores the new time, so there is one early wake at most per item.

Each item's wakes are counted per ready episode. An item that leaves `ready`
and comes back starts a new episode with a count of zero.

### Work that comes back

An approved item that waits for its pull request isn't `ready`, and most of the time the next
step is someone else's. CAO wakes the conductor when the next step is yours:

| The last reading of the item's pull request says | The note says |
|---|---|
| It is open and `ci` is `red`: a check fails on this pull request and not everywhere | `a check failed` |
| It is open and `changes_requested_at` has a time: a request for changes stands on the newest commit | `changes requested` |
| It is closed without a merge | `closed without a merge` |
| It is merged, but into another branch than the check names, or with CI that isn't green or still running | `merged, but the check doesn't pass` |

The item's pull request is one that its check names, or one that it waits for with a hold on
`pr:owner/name:N:merged` or `pr:owner/name:N:review`. So an item whose check is a file comes back
too, if it's held until its pull request merges. For a pull request that only a hold names, the
first two rows apply, and it comes back when the pull request is closed without a merge. A hold on
`:merged` ends then. If that makes the item `ready`, it's told as that one event and not again as
ready work. If another hold still keeps it, the close isn't told, and the item wakes as ordinary
ready work when the last hold ends. A hold on `:review` doesn't end, also not by a merge: release it,
or ask for something else.

A hold can also wait for a pull request that somebody else has to fix. CAO can't see that, so the
feeder says it with `"ours": false`. Then its failed checks and requests for changes are quiet. When
it's closed without a merge, an item whose own check waits for it comes back, because that item can't
finish any more. An item whose hold on `:merged` ended with it is ordinary ready work. A hold on
`:review` stays quiet, and so does an item whose check can't pass after a merge: `stuck` in
`GET /backlog/workplaces/{slug}/github` names the latter. Without the field, the pull request counts
as yours.

The last two wake only when they keep the whole check from passing. In an `any` of two pull
requests, a closed one is quiet while the other can still pass.

The item keeps its state and rule, such as `waiting / github_pending`. An item whose worker has
delivered counts too. An item that waits for a dependency, is parked, has a worker on it or
has no approval stays quiet. So does an item with a hold, unless each of its holds waits for that
same pull request (`pr:owner/name:N:...`) and for somebody other than `user`. An item that only its
holds connect to pull requests may wait for several of them. Any hold that names no pull request,
such as `--on none`, keeps the item quiet.

Each event wakes once. A failed check is the same event while the head commit is the same, also
after a rerun, and so is a closed or merged pull request. A request for changes is the same event
while its time is the same. A new commit that fails and a new request are new events. While the
event stands, [reminders](#the-wake-rule) follow. A [message](#waking-an-idle-conductor) that ends as
`failed`, `orphaned` or `lost` didn't tell the event: CAO tries again after `spacing_seconds`, up to
three times in all, and then the reminders follow. Gates 1, 3 and 6 don't apply, because nothing is
started. The other gates and limits do. An item that came back for two reasons gets a wake for each.
A message that still waits in the inbox is taken back when one of the events it names is over.

CAO knows only what your feeder files:

- A feeder that doesn't send `changes_requested_at` leaves requests for changes unknown, and
  no review wakes the conductor. `review_at` says that somebody reviewed, not what they asked for.
- `red_shared`, `pending` and `incomplete` don't wake while the pull request is open, nor does a
  comment.
- When the readings stop, nothing wakes for the pull request, and an item whose check needs them
  reads `unknown / source_unavailable`. The same event isn't told again when they come back. An item
  that became `ready` by a close keeps its reminders. If two of its pull requests closed at once,
  the note can then name one of them for both.

A fix-CI item, which becomes `ready` when CI fails, is woken as ready work, as before. While it's
`ready` or a worker is on it, or when its worker has delivered and the check still fails, only that
item tells the failure. Other items that wait for the same pull request stay quiet about it. If the
fix-CI item is parked, on hold or without approval, they tell it. The other events are told by the
item that waits for the pull request in its check, not by the fix-CI item as well. Items that only
have a hold on the pull request tell an event only if no other open item names it in its check.
Of several items that could tell an event, the first in wake order does, once for all of them.

### Handing work to the conductor

This works for a conductor that runs Claude Code. Other providers have no such
hook in CAO yet.

The short way: answer yes to the second question of
[`cao workplace init`](#set-it-up-with-three-commands), then start the conductor with
`cao launch --agents code_supervisor --workplace SLUG --provider claude_code`. CAO passes
the hook to that one agent and writes no Claude Code settings file. If the managed
settings files on this machine block such a hook, the launch says so and passes none.

To set it up by hand, or for a conductor that you start another way:

1. Set the mode and restart the server. This comes first, because the
   `cao conductor` commands exist only while attempts are on:

   ```json
   {"backlog": {"enabled": true, "attempts": {"enabled": true},
                "mcp": {"enabled": true}, "wake": {"mode": "on"}},
    "tasks": {"enabled": true}}
   ```

2. Add the hook to the Claude Code settings that the conductor reads, such as
   `.claude/settings.json` in its project, with your workplace's slug:

   ```json
   {"hooks": {"Stop": [{"hooks": [
     {"type": "command", "command": "cao-stop-hook --workplace SLUG || true", "timeout": 10}
   ]}]}}
   ```

   CAO doesn't edit these settings. Keep the `|| true`: it lets the conductor
   stop even where `cao-stop-hook` isn't installed. If your managed settings
   allow only managed hooks, Claude Code ignores the hook in a project file, so
   add it to the managed settings.

3. Start the conductor, then [bind it](#conductor) to the workplace. If it was
   already running and `backlog.mcp.enabled` is new, start it again first: its
   MCP server reads that setting only when it starts. A binding names one launch,
   so bind again each time you restart the conductor.

When the conductor ends a turn and work is ready, it goes on with a note like
this one:

```text
ready: b-117 (light) "Fix the doctor sweep"; x-9 (heavy) "Port the hook" [backlog cao wake 3f2a9c1d0b7e, as of 14:05Z]
This list may be out of date by the time you read it; check backlog_list or `cao backlog list --state ready --workplace cao`.
Start one with backlog_start or say why not.
```

Work that came back is in the same note, after the ready items. `backlog_start` can't start it.
A note with nothing else reads like this one:

```text
came back: b-120 (owner/name#12, changes requested) "Add the export" [backlog cao wake 9c1d0b7e3f2a, as of 14:05Z]
What came back needs a decision or work on its pull request. backlog_start can't start it while it waits.
Handle one now or say why not.
```

The note lists the items the [wake rule](#the-wake-rule) picks. A title is cut
to 60 characters and quoted, and each control or invisible character in it is a
space. The first line has at most 600 characters. An item that doesn't fit isn't
counted, so a later note can list it. `cao backlog wakes --workplace SLUG` lists
every handover, newest first, as `stop_hook  claimed` with its items.

The hook never keeps a conductor from stopping for long:

- It hands over work once per stop. When Claude Code says that the turn is
  already a continued one, the hook does nothing.
- One conductor launch gets at most one note per `min_interval_seconds`. An item
  comes back only after `spacing_seconds`, and after `max_per_episode` times
  in a ready episode only as a [reminder](#the-wake-rule). The limits are stored, so they hold over a restart.
- It gives up after 3 seconds, and every path of the program exits 0. When the
  server is down, slow or has nothing, the conductor stops as usual.

**Known limit: a claim that finishes too late still counts.** The server doesn't
know when the hook gives up. If a slow server finishes a claim after the hook's
3 seconds, the conductor never sees the note, but the work counts as handed over.
The ledger has its `stop_hook  claimed` row and `last_result` is `items`. The
next note waits `min_interval_seconds`, and the item waits `spacing_seconds` and
has used one of its `max_per_episode` wakes. Work that came back counts as told, so it waits 24
hours for its reminder. The item stays `ready`, so
`cao backlog list --state ready --workplace SLUG` still shows it.

**The hook doesn't tell an idle conductor about new work.** It asks only when a
turn ends, and CAO applies a change to the list about 2 seconds after it is made.
Work that becomes ready after the hook has asked, including work that the
conductor unblocked just before it ended its turn, waits for the next turn end,
or for a message if you switch those on.

A session that isn't a CAO terminal makes no request. Any other CAO terminal,
such as a worker's, gets an empty answer, and nothing is written. A second
Claude Code session that runs inside the conductor's own terminal counts as the
conductor, so it can take the note.

**To see whether the hook runs,** look at `wake.hook` in
`cao backlog status --workplace SLUG`:

| Field | Meaning |
|---|---|
| `calls_since_start` | The bound conductor's calls since the server started |
| `last_call_at` | When the last one came (epoch ms), or null |
| `last_result` | `items` (work handed over), `empty` (nothing was ready at that moment, or a limit held it back), `busy` (a refresh or the database was busy; the next stop asks again), `replay` (a repeated request got its first answer), `dry_run`, or `error` (the claim failed and handed over nothing; the next stop asks again, and the server log has a line `Backlog wake claim failed` with the type of the error) |

If `calls_since_start` stays 0 while the conductor ends turns, the hook isn't
reaching the server, or its terminal isn't the bound conductor. In a dry run
the hook gets no work, and `wake.hook` appears after its first call, so you can
test the setup before you turn wakes on. For the reason of a single run, set
`CAO_HOOK_DEBUG=1` in the hook's environment: it then prints one line to standard
error. The hook uses `CAO_API_HOST`, `CAO_API_PORT` and, when set,
`CAO_AUTH_LOCAL_TOKEN`, and calls only a server on this machine.

### Waking an idle conductor

With `backlog.wake.message` set to `true`, a refresh that finds ready work also
puts a message in the bound conductor's inbox. The inbox types it as it types
every message, once the conductor is ready for input, whatever its provider and
with or without the hook. The [wake rule](#the-wake-rule) and its
limits are shared with the hook.

Add the key to the `wake` block and restart the server:

```json
{"backlog": {"enabled": true, "attempts": {"enabled": true},
             "mcp": {"enabled": true}, "wake": {"mode": "on", "message": true}},
 "tasks": {"enabled": true}}
```

The conductor then sees the hook's note without its last line:

```text
ready: b-117 (light) "Fix the doctor sweep" [backlog cao wake 3f2a9c1d0b7e, as of 14:05Z]
This list may be out of date by the time you read it; check backlog_list or `cao backlog list --state ready --workplace cao`.
```

If the message waited 10 minutes or longer, the inbox puts its
[late note](inbox-delivery.md#late-messages) in front. If other messages wait too, the
inbox may [type them together](inbox-delivery.md#messages-typed-together), each under
its own label.

The message is a system notice, with the conductor as its own sender. It answers
nobody: it opens and closes no delegation.

**One message at a time.** While a message for this conductor launch waits or is
being typed, no second one is sent. A conductor that is bound to several workplaces
also has only one waiting: the other workplaces read `outstanding_message`, and one of
them sends next once it is typed. Their hook calls aren't held back, but their messages
are, for as long as the first one waits. In rare cases two messages can wait: when the
inbox puts a message back that CAO already took for typed, or when storing one takes
more than 30 seconds while another workplace sends. CAO takes a waiting message back, and a newer
one may replace it, when:

- none of its items can be started any more, or still needs work on its pull request;
- the hook hands over work. It takes the message back first, so no item comes both
  ways;
- the conductor is unbound, has ended or is another launch;
- it has waited for `spacing_seconds`, unless messages have stopped arriving (see
  below).

A message that was taken back was never typed, so it doesn't count as a wake. It
stays in the inbox as `failed`, with an error that says the backlog withdrew it. A
message that is already being typed can't be taken back. The hook gets nothing
until its outcome is known.

`spacing_seconds` and `min_interval_seconds` count from when CAO saw that the
message was typed, not from when it was sent, so they also hold for a conductor that
was busy for hours. A message is stored and recorded in separate steps. If the
server stops between them, the next refresh finds the message by its text, or
records it as `lost`. It never sends that message again. The items get a new one
after `spacing_seconds`.

**When messages don't arrive,** `cao backlog needs-you` says so:

- `wake_stalled`: three messages were taken back because they waited for
  `spacing_seconds`, and none was typed in between. Work that the hook hands over, or a
  message that failed, doesn't restart the count. The next message then stays in the
  inbox while one of its items can be started. The state clears when one is typed or
  when a new launch is bound. It stays although the hook hands over work. A conductor
  that is busy with one turn for three times `spacing_seconds` sets it too, because each
  waiting message is taken back after `spacing_seconds`.
- `wake_failing`: the inbox gave up on three messages in a row. CAO then sends at most
  one message an hour for this workplace, to find out whether the conductor can be
  reached again. That message stays in the inbox while one of its items can be
  started. The state clears when one is typed, when the hook hands over work or when a new launch
  is bound.

Neither stops the hook.

You also see one of these when the conductor's tmux session ended outside CAO. CAO
can still show that terminal as idle and its binding as `live`, but a message to it
is never recorded as `pasted`. Start a conductor and [bind it](#conductor). A failed
message counts as a wake only for the launch it was sent to, so the new conductor is
offered the same items. If you later bind the old launch again, its failed messages
don't count for it either.

An item that reached `max_per_episode`, or that came back and had three failed messages, is sent
again to the same launch only as a [reminder](#the-wake-rule), because a failed message may have
been typed. A ready one shows as [`late`](#late-items). If no item is below its limit or due for a reminder, no
try goes out.
Then start the conductor again and bind the new launch, or start the items yourself.
With `max_per_episode` below 3, or after earlier wakes, an item can reach the limit
before the third failure, and then there is no `wake_failing` row.

To take a waiting message back yourself, run this in a terminal outside CAO:

```bash
cao backlog wakes --workplace SLUG --withdraw
```

It says whether a message was waiting. The option exists only while the setting is
on, and its route until the server restarts. The next refresh may send a new message.

To switch messages off, follow these steps in this order:

1. Take the waiting message back:
   `cao backlog wakes --workplace SLUG --withdraw`. Do this for each workplace.
2. Set `backlog.wake.message` to `false`. From now on `--withdraw` is gone.
3. Restart the server right away.

A refresh before the restart can still send a new message. The inbox then delivers
that one as usual, and CAO no longer takes it back when it is out of date. After the
restart no more are sent, and the hook hands over the items of the last one only
after `spacing_seconds`. CAO doesn't record its outcome any more either: even after it is
typed, it stays `queued` in the ledger and `outstanding` in the status.

### Preview, ledger and status

```bash
cao backlog wakes --workplace SLUG --preview   # what the next pass or claim would pick
cao backlog wakes --workplace SLUG             # the wake ledger, newest first
cao backlog wakes --workplace SLUG --after CURSOR --json
```

The preview reads the last committed projection and writes nothing. For each
such item it shows the decision, the episode, the wake count and
`ready_before_counts`, which is true when the item passes gates 1 to 6 and only
the episode cap or spacing can hold it back. It
lists the items a dry-run pass, or in `on` the hook's next claim, would pick in
`would_send`, which is empty while a workplace gate is closed. With messages on it
lists what the next message would hold. The three gates for messages are
`outstanding_message` (one is waiting or being typed), `wake_stalled` and
`wake_failing`. A conductor bind or clear that is still pending reads
as `unbound` in the preview and in status, as it will in the next pass.

In `on`, each claim that hands over work writes one ledger row with path
`stop_hook` and status `claimed`. Each message writes one with path `message`, and
its status follows what became of it:

| Status | Meaning |
|---|---|
| `enqueuing` | About to be stored in the inbox |
| `queued` | In the inbox, or typed a moment ago |
| `pasted` | Typed into the terminal, and still marked delivered 30 seconds or more later |
| `withdrawn` | Taken back before it was typed; its wake count is given back |
| `failed` | The inbox gave up on it. It may have been typed, so it still counts as a wake for that conductor launch |
| `orphaned` | The conductor's terminal was gone. It doesn't count for the next launch |
| `lost` | There is no message in the inbox: the server stopped before it was stored, storing it failed, or the inbox no longer has it. It still counts as a wake for that conductor launch, so a ready item whose message can't be stored ends at `max_per_episode` and shows as [`late`](#late-items) |

Statuses are updated by a refresh, a hook call or `--withdraw`. In a dry run, each pass
that picks items writes one with path and status
`dry_run`, the conductor gate, the refresh it came from and the picked items.
The pass runs once, after a refresh succeeds, and spacing then holds back the
items it picked. A unique index also allows only one row per refresh and path.
The ledger
stores IDs, times and counts, never titles or other item text; the route adds each item's key.

Per workplace, `GET /backlog/status?workplace=SLUG` reports `wake` with the
mode, the conductor gate, the workplace gate (null when open),
`message_path` (`off`, or with messages on `ok`, `stalled` or `failing`), the
wake ID of a message with no outcome yet in `outstanding`, when the state last
changed, the last skip reason and
[`hook`](#handing-work-to-the-conductor).
In the preview and in a claim's answer, an item that came back has `returned` with the pull
request and the reason.
`cao backlog show` adds the item's `wake`: its episode, wake count, last wake
time and path, and `"simulated": true` in a dry run.

### Late items

A ready item is late when it should have been started by now. The wake pass
marks it with one of two reasons:

- `woken_not_started`: it has had `max_per_episode` wakes in this ready episode,
  the last one at least `spacing_seconds` ago, and it still passes gates 1 to 6.
- `ready_too_long`: it has been ready for `late_ready_hours` or more in the same
  episode, even if it was never woken.

When both hold, the reason is `woken_not_started`. An item marked
`ready_too_long` can change to `woken_not_started` later and keeps its first
time; no other change happens. The mark lasts until the episode ends. If the
clock steps back, a last wake time later than now counts as elapsed, as with
spacing, but a ready time later than now counts as zero hours.

Late is only a mark. It never changes an item's state, rule, `ready_since` or
episode. While the item isn't `ready / eligible`, for example during a short
source outage, the mark is kept but not shown.

`cao backlog show` and the item list (`cao backlog list --json`) add `late` to
each item: null, or its `reason`, the time it was marked in `since`, and
`simulated`. In a dry run `simulated` is true, because a dry run writes its
marks to their own columns, and they never count as real ones.

### What needs you

```bash
cao backlog needs-you --workplace SLUG          # a line per row, then its group or ask
cao backlog needs-you --workplace SLUG --json
```

This lists what in the workplace waits for a person, from the last refresh. It
writes nothing. Rows come in this order, then oldest first, then by key:

| Reason | When | Suggested action |
|---|---|---|
| `conductor_unbound` | A wake pass found no live conductor or a refresh recorded a lost binding, and there is an open item beyond drafts and parked items | Bind one with `cao conductor backlog set` |
| `wake_failing` | The inbox gave up on three [messages](#waking-an-idle-conductor) to the conductor in a row | `cao backlog wakes`, then look at the conductor's inbox and terminal. If it can't be reached, start it again and bind the new launch |
| `wake_stalled` | Three messages to the conductor waited too long, and none was typed in between | The same |
| `approval_required` | Items wait for approval: one row per group, named after its oldest waiting item, or one per item with no group | `cao backlog approve` |
| `person_accept` | An item is delivered, or is ready with a check only a person can pass, and your acceptance can change the outcome | `cao backlog accept` |
| `delivered_check_failing` | An item is delivered, its check fails, and the check has no person leaf | `cao backlog close-attempt` |
| `dependency_cancelled` | An open item has a dependency or active hold on a cancelled item | Review `cancelled_prerequisite`, then run the suggested `cao backlog undepend` or `cao backlog release` if the item can proceed |
| `user_hold` | An active hold waits on exactly `user` | Review the question with `cao backlog answer`, or use `cao backlog release` for the specific hold |
| `late` | The item is late | `cao backlog show` |

An item is listed once, under the first reason it meets. For `person_accept`,
your acceptance counts as able to change the outcome when every other leaf of the
check passes or is unknown, or when the acceptance passes the check by itself, as
in an `any`. The rule counts leaves and doesn't follow nesting, such as `all`
inside `any` or `any` inside `all`, so it can miss an item your acceptance would
finish. A delivered item whose check
has a person leaf and fails isn't listed either when your acceptance can't change
the outcome, for example when an artifact leaf fails too, or the person leaf is
for someone else; `cao backlog show` still shows it.

A cancelled prerequisite stays blocking. Replace or remove each dependency
or release its hold after deciding what the work still needs. The suggested
command addresses one blocker at a time.

From your own shell on the host running CAO, use:

```sh
cao backlog answer --workplace SLUG
```

It shows every active hold on `user` with its item key, title and question, oldest
first, including multiple questions on one item. Answer yes to “Let this step go
on?” to queue a release for that hold at the next refresh, or no to skip it. The
command checks what happened to each release and tells you if it is still queued.
CAO doesn't store your answer to the hold's question. Tell the conductor what you
decided. The command uses the same direct local
operator trust as `cao backlog release` and also refuses to run inside a CAO
terminal. Run it in a shell on the server if you use CAO through a proxy.

An item with no valid check can't be approved: `cao backlog approve` is refused
with `invalid_check`, for its whole group too. Give it a check first with
`cao backlog set-check`.

Each row has `kind` (`backlog_item` or `backlog_workplace`), `id`,
`waiting_since` (ISO 8601, UTC), `workplace`, `reason`, `who` and `action`, and
an item's row also has `item_id` and `key`. In a dry run a `late` row has
`"simulated": true`. `action` is a command built only from checked ids, so it is
safe to paste. Text that a person or an agent wrote is never in it: a `user_hold`
row has the hold's `ask`, and a group's approval row has its `group`. A group name
goes into the command only if it starts with a letter or digit and has only
letters, digits and `._:/-`. Any other name shows as `<group>`, for you to fill
in. The text output prints `group` and `ask` on their own line and
shows control characters as `?`. The shared [`GET /needs-you`](api.md#events-and-ag-ui)
lists the rows too, as `kind`, `id` and `waiting_since` only, when
`backlog.wake.needs_you_feed` is `true`. It is off by default.

### Events

A dry-run pass, a message, or a claim that hands over work, records `wake_sent` (the wake,
its path and item count) and one `wake_item` per picked item, with its wake
count. `simulated` is true only for the dry run. A message also records
`wake_queued` with its inbox row number once it is stored, and `wake_delivered` with
its outcome in `delivery`.

These passes record `wake_skipped` with the reason, but only when the reason changes
from the last pass:

- a dry-run pass that wakes nothing;
- with messages on, any pass that sends nothing;
- in `on`, any pass that finds a workplace gate closed;
- in every mode, a pass that finds that the list has changed since its refresh.

Recording a skip is best effort: a pass that meets a busy database only logs it.

Marking an item late records `late` on the item, with the reason, the episode,
`ready_since` and `simulated`, once per episode, reason and mode. If a stored number is
out of range, the event leaves it out and the server log names the field; the wake itself
goes on. These events go to the backlog history and, with `events.enabled`, to the event
journal.

### Turning wakes off

Remove the `wake` block, or set `"mode": "off"`, and restart the server. The
Stop hook can stay in the Claude Code settings: it does nothing then. The
wake routes, the two commands and the `late` fields go away, and the tables and
their rows stay in place for a later release. The wake events stay in the
backlog history too, so an item's history still lists its earlier `wake_item`
and `late` events. Wakes never
change items, attempts, requests or the projection, so there is nothing to roll
back.
