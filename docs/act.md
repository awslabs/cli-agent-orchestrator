# Outward actions (`cao act`)

`cao act check` shows what an action would make public, before anything is sent. It measures and
stops there: it never pushes, never opens a pull request and never changes your repository.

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
| `--base` | The branch the change is compared with |
| `--branch` | The name of the branch on GitHub |
| `--head` | The local commit to send. Default `HEAD` |
| `--local-base` | A local revision to compare with when GitHub's base can't be used |
| `--title-file`, `--body-file` | UTF-8 files with the exact title and text. They are read as they are, so a last newline counts |
| `--online` | Ask GitHub once |
| `--json` | Print one JSON object |

Only these two actions work, only on github.com, and only if the branch and its base are in the same
repository: a pull request from a fork can't be checked yet. Other hosts, comments and edits of a
pull request's text answer "not supported yet".

## What is measured

- **Files and lines** are an estimate of what the pull request will show. They are counted here,
  from the merge base of the base branch and your commit, with the Git attributes that are
  committed. Your own Git settings don't change them, but GitHub's count can still differ. Work
  that you merged from `main` is not counted.
- **The secret scan covers more than that.** It reads every outgoing commit: message, file names
  and files. A key that one commit adds and the next one removes still goes out with the first.
  The answer names the pattern and the place, never the text.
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

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Everything was measured. The answer can still hold a `blocker` |
| 2 | Wrong use, or `act.enabled` is off |
| 3 | Something is unknown. The reasons say what |

## JSON

`--json` prints one object with `schema_version`, `mode`, `kind`, `target`, `measurement`,
`decision` and `reasons`. `decision` is always `null`: the check has no rules yet.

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

| Effect | Codes |
|---|---|
| `blocker`: this can't be sent as it is | `secret_found`, `non_fast_forward`, `destination_absent`, `destination_exists`, `pull_request_exists` |
| `notice`: good to know | `protected_path` |
| `incomplete`: not supported | `kind_not_supported`, `host_not_supported` |
| `incomplete`: GitHub | `offline`, `github_unavailable`, `github_read_failed`, `github_reply_invalid`, `github_truncated`, `repository_mismatch`, `target_not_checked`, `base_absent` |
| `incomplete`: this clone | `repository_unreadable`, `revision_not_found`, `revision_ambiguous`, `history_shallow`, `base_unknown`, `base_assumed`, `base_not_local`, `destination_not_local`, `merge_base_unclear`, `objects_missing`, `git_failed` |
| `incomplete`: the content | `lines_unknown`, `rename_limit`, `content_opaque`, `scan_limit` |

`content_opaque` means that some content is not plain UTF-8 text, for example an image or a Git LFS
pointer. `scan_limit` means that there was more than one check reads: 2,000 commits, 4 MiB per file,
64 MiB of files together or a 32 MiB list of changes. `rename_limit` means that there were too many
changed files to find every rename, so a renamed file can count as one removed and one added.
