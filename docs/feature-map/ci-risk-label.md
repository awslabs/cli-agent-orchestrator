# CI risk label

## What exists

`scripts/risk_label.py` classifies changed paths and addition/deletion counts. Only
paths owned by `.github/CODEOWNERS` produce `risk: high`; unowned sensitive paths or
large changes produce `risk: medium`. The label is informational, never a required
check or a merge blocker. See [the CI guide](../../DEVELOPMENT.md#informational-pr-risk-label).

## How a user reaches it

The scheduled workflow on `main` labels open pull requests about every 15 minutes.
On upstream main, a failed or cancelled classify or apply job triggers an alert
that opens or updates one tracking issue labelled `risk-label-failure`.
Maintainers may dispatch `Risk Label` manually, optionally specifying one open PR number.
Run the script directly with a JSON array on stdin for a local classification.

## How to drive it

```bash
printf '%s\n' '[{"path":"README.md","additions":1,"deletions":0}]' | python3 scripts/risk_label.py
```

The output starts with `{"label": "risk: low", "rules": []}`, followed by
`risk: low (no rules matched)`.

## What usually lies

- Symptom: the risk label reflects an older revision. Cause: scheduled runs can lag
  by up to about 15 minutes, plus GitHub scheduler delay and run time, and skip PRs
  whose heads change before application.
  Fix: wait for the next run or manually dispatch `Risk Label` from `main`.
- Symptom: a PR has no risk label. Cause: 300 or more files in its SHA-pinned
  comparison, an empty change, an API error, a low API budget, or a rejected
  classifier input leaves no label rather than a possibly inaccurate low-risk label. Fix: inspect the run summary and split
  the change or fix its inputs.
- Symptom: every run fails and no risk label changes. Cause: one of the repository labels
  `risk: low`, `risk: medium` or `risk: high` is missing; `apply` stops before any label
  write without all three. Fix: create the missing label in the repository settings.
- Symptom: an issue labelled `risk-label-failure` is open. Cause: a run failed, timed out or was cancelled; the
  `alert` job opens that issue, assigned to `fanhongy`, its owner, and edits its body
  with the latest failed run's link while it stays open. Fix: read the linked run's log,
  fix the cause, and close the issue once a run passes.
- Symptom: a run fails and some risk labels disappear. Cause: the API budget
  allowed stripping stale labels but not classification. Fix: wait for refresh and retry.
- Symptom: a run fails without label changes. Cause: not enough API budget remains
  even to strip labels; existing risk labels may stay stale until the hourly
  budget refresh if other workflows exhaust the repository's shared `GITHUB_TOKEN`
  budget. Fix: wait for the budget to refresh and retry.
- Symptom: `risk: high` looks like an approval. Cause: only CODEOWNERS ownership
  raises risk to high (`scripts/risk_label.py:149`, `scripts/risk_label.py:162`).
  Fix: check `.github/CODEOWNERS` and obtain the required review separately.
- Symptom: a huge lockfile diff shows no `large_lines` or `large_files` rule.
  Cause: lockfiles are excluded from size counts (`scripts/risk_label.py:155`).
  Fix: review its dependencies rule separately (`scripts/risk_label.py:34`,
  `scripts/risk_label.py:150`).
