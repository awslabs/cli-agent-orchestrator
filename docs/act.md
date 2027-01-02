# Outward actions (`cao act`)

`cao act check` shows what an action would make public, before anything is sent. Your
[rules](#rules-and-the-decision) decide whether the answer is allow, ask or refuse.
[`cao act propose`](#propose-a-pull-request) saves a pull request that an agent wants to open, so
that a person can read it. No command here pushes, opens a pull request or changes your repository.

It is off by default. Switch it on once:

```bash
cao config set act.enabled true
```

## Check a pull request

You need a local clone with the change committed, and the title and the text in files. Run this in
the clone:

```bash
cao act check open_pr --workplace shop --repo acme/shop --base main --local-base origin/main \
  --branch fix/login --title-file title.txt --body-file body.txt
```

```text
Preview · acme/shop · fix/login → main
Decision: refuse · not measured: offline, base_assumed
Title: Fix the login timeout on slow networks\n
1 file, about +2 −1 against local origin/main
Outgoing commits: 1
Secret scan: nothing found so far, but not everything was scanned
Destination unknown
incomplete: offline · GitHub was not asked; add --online for one read
incomplete: base_assumed · what the local base holds was not scanned; GitHub may lack some of it
Measurement incomplete · nothing was sent · exit 3
```

Without `--online` nothing leaves your machine, so the state of GitHub is unknown and the check is
incomplete. With `--online` CAO makes one read through your own `gh` login. It sends the names of
the repository and the branches, not your text or your commits. If one of these names matches a
secret pattern, GitHub is not asked at all.

What blocks comes first in the answer. The title is shown on one line, so a newline at the end of
the file shows as `\n`: it is part of the title that you would send.

`cao act check push_branch` measures a push to a branch that is already on GitHub. It takes no
title or text, and also says whether the push is a fast-forward.

| Option | Meaning |
|---|---|
| `--workplace` | A short name for your workplace: lower-case letters, digits, `-` and `_`. Required |
| `--repo` | The GitHub repository, `OWNER/NAME`. Required |
| `--base` | The branch the change is compared with. Required |
| `--branch` | The name of the branch on GitHub. Required |
| `--head` | The local commit to send. Default `HEAD` |
| `--local-base` | A local revision to compare with when GitHub's base can't be used |
| `--title-file`, `--body-file` | UTF-8 files with the exact title and text. They are read as they are, so a last newline counts. `open_pr` needs `--title-file` |
| `--online` | Ask GitHub once |
| `--json` | Print one JSON object |

Only these two actions work, only on github.com, and only if the branch and its base are in the same
repository: a pull request from a fork can't be checked yet. Other hosts, comments and edits of a
pull request's text answer "not supported yet".

## Propose a pull request

An agent, or you, saves the pull request. The options are those of `check`, without `--local-base`
and `--online`:

```bash
cao act propose open_pr --workplace shop --repo acme/shop --base main --branch fix/login \
  --title-file title.txt --body-file body.txt
```

```text
Proposal · acme/shop · fix/login → main
Decision: ask · rules_missing · there is no rules file
Title: Wait longer for the login
1 file, about +2 −1 against GitHub's main
Outgoing commits: 1
Secret scan: no pattern match
Destination absent
Measurement complete · nothing was sent
Saved as 7b82b771 · waits for a person until 2027-01-02 08:33 UTC
A person can read it with: cao act status 7b82b771
```

Only `open_pr` works. `propose` asks GitHub once, as `check --online` does, unless it stops earlier:
for a wrong option, a clone that can't be read or a name that matches a secret pattern. Your rules
make no difference here: also what a rule allows waits for a person. What the check refuses is not
saved, and neither is a branch without a new commit (`nothing_to_send`).

The base commit has to be in your clone, because `propose` fetches nothing. If it isn't, the answer
is `base_not_local` with the `git fetch` command that gets it. Run that and propose again.

CAO has limits here: 256 characters for the title, 65,536 for the text and 32 MiB for the packed
commits. The title is one line without spaces around it, so write its file without a newline at the
end.

What is saved is a copy: the commits, the title and the text. If you change the branch later, the
proposal stays as it was; reject it and propose again.

The same proposal a second time gives back the first one, as long as that one waits, with what was
measured for it. That is also so if GitHub would refuse it now, for example because the base branch
has the commits already. If the base branch has moved on GitHub since, one line says so. If the saved
copy can't be read, the answer has the id and what was saved, says what is missing and ends with exit
code 3. CAO can only find the first one after GitHub has answered.

### Read and reject

`cao act status` lists what waits. `cao act status ID` shows one proposal in full, as it was saved,
and asks GitHub nothing. [`--online`](#compare-with-github-as-it-is-now) does.

```text
Open a pull request in acme/shop · fix/login → main
Proposal 7b82b771 · waiting · workplace shop
Asked by: launch 41, 2026-12-30 08:33 UTC
Base: 27a22db7d0c0c273ea4e8b1d410a6b187ba54dbd, where GitHub's main was then
Head: 5a268a71c6dbdb61f45de920efe1b52b80cdfa9f
Waits until: 2027-01-02 08:33 UTC
1 file, about +2 −1 against GitHub's main
Outgoing commits: 1
  | 5a268a71c6db Wait longer for the login
Secret scan: no pattern match
Changes: env -i ... git ... diff 27a22db7d0c0...5a268a71c6db
History: env -i ... git ... log -c 27a22db7d0c0..5a268a71c6db
Title: Wait longer for the login
Text:
  | The login gave up after 5 seconds on slow networks.
  |
  | Now it waits 30 seconds and tries twice.
A backslash is shown as two, a control or invisible character as an escape.
Nothing was sent
```

The two `git` commands are shortened here. The first shows the change that was measured, the second
what each commit changes. They read the copy as the measurement does: with the attributes in the
proposed commit and without your own Git settings. Status lists the first lines of at most 50 commits;
the second command shows all.

Text from the proposal stands behind a `|`, so it can't look like a line of CAO. `Text: none` means
that no text was given, `Text: empty` that its file was empty.

"Asked by" is the CAO launch whose terminal ran the command. It is a hint, not a proof.

`cao act reject ID --reason "Too big"` ends a proposal. A reason with a key in it is refused. A
proposal that waited for three days ends when the next `propose`, `status` or `reject` runs; without
one it stays. When a proposal ends, CAO clears its title and text and removes the copy of its commits.
If the copy of a proposal that you reject or look at is still there, the answer says where and why:
another command uses it, it can't be read or removed, or you put something else into its folder. This is no
secure erasure: old bytes can stay on the disk or in a backup. The repository, the branches, the
commit ids, the outcome and your reason stay; `cao act status ID` still shows them.

### Compare with GitHub as it is now

A proposal can wait for days, and GitHub changes meanwhile. `cao act status ID --online` measures the
saved commits again, against the base branch as it is now:

```text
Open a pull request in acme/shop · fix/login → main
Proposal 7b82b771 · waiting · workplace shop
Asked by: launch 41, 2026-12-30 08:33 UTC
GitHub was asked just now, as stan
Branch on GitHub: absent · open pull request: no
Base: 91c0e4…, where GitHub's main is now; it was 27a22d… when this was proposed
...
```

The ids are shortened here. The size, the commits, the secret scan and the two `git` commands are then
about the commits that the new base lacks. The answer also says what stands in the way now: the branch
or its pull request is on GitHub already (`destination_exists`, `pull_request_exists`), or the base
branch has the commits (`nothing_to_send`). CAO looks only for an open pull request of this branch, not
for a closed or merged one. If the commits were squashed or rebased when they were merged, they still
count as outgoing. It changes nothing in the proposal, and nothing is sent.

CAO makes one read through your own `gh`, or two if it has to fetch, and shows its account. If the copy doesn't have the base
commit, CAO fetches the base branch from github.com into the copy, not into your clone. It uses https
and the login of `gh`, also if your clone uses an SSH key; Git gets the token from `gh`, not from CAO.
Your Git settings don't count for this fetch, so a proxy or a certificate that is set only there isn't
used. In the environment, `https_proxy`, `all_proxy` and `no_proxy` count, also in capital letters. CAO
drops `GIT_SSL_CAINFO` and every other variable that starts with `GIT_`, so a certificate has to be one
that your Git trusts without them. GitHub learns which commit was the base before, and no other commit
of your clone. A fetch stops after 10 minutes. If the base branch moves meanwhile, the answer says "try
again" (`base_moved`).

GitHub's own id of the repository has to be the saved one. The address of a fetch has only the name, so
CAO reads GitHub again after it. The answer shows the branch and the pull request as they are then.

If the clone is gone, the fetch gets the whole history of the base branch, which can take a while in a
large repository. After that, `cao act status ID` without `--online` works again, too. If the base
branch was rewritten as well, commits that only the clone had can stay missing.

The exit code is 3 if anything is unknown, as for `check`: GitHub did not answer, a limit was reached,
or a file has no line count. The answer names each missing fact with its [code](#json), shows what is
known, and leaves out a `git` command that would not work. A branch or a pull request that is in the way
is a known fact, so that alone ends with 0.

### Where it is

The title and the text are in CAO's database, in a table that the first `propose` makes. The commits
are in a folder of their own, `act/WORKPLACE/actions/ID` in CAO's home. Both are only for your user,
and like the rules they are no protection against a program that runs as you. If other users can read
the database file, the commands stop. They also stop if one of these folders is a link. If you switch
`act.enabled` off, what was saved stays.

At first the folder holds only the outgoing commits and borrows older history from your clone. If you
delete or move the clone, the ids, the title and the text are still shown, but the size and the secret
scan are not. Use `--online` then, or reject the proposal and propose it again.

`--online` can add commits of the base branch to the folder. While the clone is there, these are only
the ones that the saved base lacks, so the copy still needs the clone. Without the clone it is the
whole history of the base branch, and then the copy usually doesn't need the clone any more.

## What is measured

- **Files and lines** are an estimate of what the pull request will show. They are counted here,
  from the merge base of the base branch and your commit, with the Git attributes that are
  committed. Your own Git settings don't change them, but GitHub's count can still differ. Work
  that you merged from `main` is not counted.
- **The secret scan covers more than that.** It reads every outgoing commit: message, file names
  and files. A key that one commit adds and the next one removes still goes out with the first.
  The answer names the pattern and the place, never the text. Two patterns are broad:
  `bearer_token` and `secret_assignment` match a word such as `token` or `password` and what
  follows it, so they also match ordinary code. All others have the form of a key.
- **`.github`** changes are listed, also one that a later commit undid.

A finding is what an outgoing commit adds. If you edit a file that already had a match and leave its
lines as they were, that match is only counted: "matches that were there before". That is also so
when the line only moved within the file, because its text was there already. A second copy of the
line is a finding. So is a match in a line you changed, in a new or renamed file, or in a file whose
earlier version can't be read.

The scan says `no pattern match` only if it read everything that would go out. If the clone is
shallow, a limit was reached, or what GitHub already has is not known, it says that not everything
was scanned. Offline that is always so with `--local-base`: the commits of that base are left out,
and GitHub may not have them all.

A submodule counts as one changed file. The content of the submodule's own repository is not
scanned. A pattern match is not proof of a secret, and no match is not proof that there is none.

## Rules and the decision

Each check ends in one decision. It is a preview: nothing is sent, and `allow` approves nothing yet.
The first step that applies gives the answer:

1. **refuse**: there is a blocker, for example a key that the outgoing commits add, or a fact is
   missing. The answer names the missing fact. Matches that were there before don't refuse. The only
   missing facts that don't refuse by themselves are `lines_unknown`, `content_opaque` and
   `lfs_pointer`. Together with a blocker or any other missing fact, they refuse too.
2. **ask**: a broad pattern matched. That looks like a secret, but can be ordinary code, so look at
   each place; the answer lists all of them. With a key as well, the check refuses. It also asks
   if the change touches `.github`, or if nothing is missing but the content or the line count of
   a file that can't be read as text: an image, another binary file or a Git LFS pointer. Look at
   the file yourself; CAO did not fully scan it. With a pointer, the file behind it was not looked
   at at all. No rule can allow these.
3. **allow**: one of your confirmed rules covers the action, within its limit.
4. **ask**: everything else.

Your rules are one file for each workplace. `cao act rules --workplace shop` shows where it is, what
it says and whether it counts:

```json
{
  "version": 1,
  "rules": [
    {"allow": "open_pr", "repo": "acme/shop", "max_lines": 150}
  ]
}
```

A rule is for exactly one repository and one action, `open_pr` or `push_branch`. There can be one
rule for each repository and action. A mistake in the file, such as a misspelled key, switches off
all rules. So does a repository name that looks like a secret, because CAO can't show it to you.

`max_lines` is the most added plus deleted lines of the pull request, as CAO estimates them. A file
that was only renamed counts as zero lines, and a copied file counts in full. Without `max_lines`,
any size is allowed.

A new or changed file allows nothing until you confirm it in a terminal:

```text
$ cao act rules confirm --workplace shop
Workplace   shop
Allow opening a pull request in acme/shop, up to 150 added plus deleted lines, as CAO estimates them
A secret, a missing fact or a change in .github is never allowed by a rule.
This is advisory: a program that runs as your user could go around it.
Type yes to confirm these rules: yes
Confirmed · advisory
```

CAO remembers the fingerprint of the file that you confirmed last. The rules count while the file
has exactly those bytes. If one byte changes, no rule applies until you confirm again or put the old
file back. The file, its folder and the `act` folder can't be links. CAO checks that just before it
opens or writes a file; it doesn't stop a program that swaps in a link at that very moment.

What you typed before the question appears is dropped, so an old `yes` can't answer it.

**The confirmation is advisory.** It shows you when the file changed. It can't stop an agent that
runs under your own user account: that agent can write the same files and can type in a terminal
too.

A rule for `push_branch` has no effect yet: CAO can't tell whose branch it is, so a push is always
refused with `branch_owner_unknown`.

## Exit codes

This is for `check`. The exit code says whether everything was measured. It is not the answer: a script or an agent has
to read `decision`.

| Code | Meaning |
|---|---|
| 0 | Everything was measured, whatever the decision is |
| 1 | Git could not check the branch names, for example because it is not installed or took too long. Nothing was measured, and the answer is `refuse` with `git_failed` |
| 2 | Wrong use, or `act.enabled` is off |
| 3 | Something is unknown. The reasons say what |

For `propose`, 0 means that the proposal is saved, or waits already and is shown in full. 1 is a
refusal or a failure, such as a full disk, and 2 is wrong use or `act.enabled` is off. 3 means that
something is unknown: nothing was saved, or the same proposal waits already but its copy can't be
measured. `action` in the JSON answer tells the two apart. If you interrupt the command, or it says
that it is not clear whether the proposal was saved, look with `cao act status`.

## JSON

`--json` prints one object with `schema_version`, `mode`, `kind`, `target`, `measurement`,
`decision` and `reasons`. That is so for the exit codes 0, 1 and 3. With 2 there is no object, only
an error message.

`propose --json` prints the same object with the `mode` `proposal` and one more field, `action`: the
`id`, the `state` (`asked`), `expires_at` in Unix seconds and `new_base`. That is the commit of the
base branch on GitHub now, if it moved since the same proposal was saved, else `null`; `measurement`
is always about the saved base. `action` is `null` if nothing was saved and nothing waits. If
a failure stopped it, there is no object, only an error message.

In `decision`, `answer` is `allow`, `ask` or `refuse`, and `reasons` lists the codes that led to it.
`rule` is the rule that covers the action, or `null`; an `over_limit` answer names its rule too.
`rules` is the state of the rules file:
`missing`, `unreadable`, `invalid`, `unconfirmed`, `changed` or `confirmed`. `trust` is always
`advisory`.

| Answer | Codes |
|---|---|
| `refuse` | Every `blocker` code below, every `incomplete` code except `lines_unknown`, `content_opaque` and `lfs_pointer` alone, `branch_owner_unknown` and `not_measured` |
| `ask` | `possible_secret`, `lines_unknown`, `content_opaque` and `lfs_pointer` if there is no blocker and nothing else is missing, `protected_path`, `no_rule`, `over_limit`, and `rules_` with the state of the file, such as `rules_changed` |
| `allow` | `rule_matched` |

`target` names the base repository and the push repository in two fields. They are the same for now.

In `measurement`, `null` means unknown, never zero. `added` and `deleted` are `null` if any changed
file has no line count, such as a binary file; `uncounted_paths` lists those files. Names and paths
are escaped, and one that matches a secret pattern is replaced.

| Field | Values |
|---|---|
| `source` | Where `base` came from: `github`, `local` or `null`. With `local`, `base_selector` is the revision you named |
| `base_ref_state`, `destination` | The two branches on GitHub: `present`, `absent` or `unknown`. `destination_oid` is the commit of the destination |
| `counts` | Always `estimate`, for `files`, `added` and `deleted` |
| `scan` | `no_pattern_match`, `pattern_found` or `incomplete` |
| `scan_coverage` | `complete` or `incomplete`, also when something was found |
| `matches_before` | How many matches were there before |

Each reason has a `code`, an `effect` and a `detail` for people. Use the code in scripts.
`secret_found` means that a pattern with the form of a key matched, `possible_secret` that a broad one
did. `findings` lists every match with its pattern and place. The text output lists at most 20 when
the check refuses, keys first.

| Effect | Codes |
|---|---|
| `blocker`: this can't be sent as it is | `secret_found`, `non_fast_forward`, `destination_absent`, `destination_exists`, `pull_request_exists`, and for `propose` also `nothing_to_send` |
| `notice`: good to know | `possible_secret`, `protected_path` |
| `incomplete`: not supported | `kind_not_supported`, `host_not_supported` |
| `incomplete`: GitHub | `offline`, `github_unavailable`, `github_read_failed`, `github_reply_invalid`, `github_truncated`, `repository_mismatch`, `target_not_checked`, `base_absent`, and for `status --online` also `fetch_failed`, `base_moved` and `account_unknown` |
| `incomplete`: this clone | `repository_unreadable`, `revision_not_found`, `revision_ambiguous`, `history_shallow`, `base_unknown`, `base_assumed`, `base_not_local`, `destination_not_local`, `merge_base_unclear`, `objects_missing`, `git_failed`, `git_too_old` |
| `incomplete`: the content | `lines_unknown`, `rename_limit`, `content_opaque`, `lfs_pointer`, `commit_opaque`, `scan_limit` |

`content_opaque` means that a file is not plain UTF-8 text, for example an image. `lfs_pointer` is a
file that only points to the real one in Git LFS. `commit_opaque` means that the message or other
data of a commit is not UTF-8. `scan_limit` means that the change is larger than what a check
reads: 2,000 commits, 4 MiB per file, 64 MiB of files together or a 32 MiB list of changes.
`git_too_old` means that files and lines were not counted, because Git before 2.41 can't read the
committed attributes this way. `rename_limit` means that there were too many changed files to find
every rename, so a renamed file can count as one removed and one added.
