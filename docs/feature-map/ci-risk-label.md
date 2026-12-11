# CI risk label

## What exists

`scripts/risk_label.py` classifies changed paths and addition/deletion counts. Only
paths owned by `.github/CODEOWNERS` produce `risk: high`; unowned sensitive paths or
large changes produce `risk: medium`. The label is informational, never a required
check or a merge blocker. See [the CI guide](../../DEVELOPMENT.md#informational-pr-risk-label).

## How a user reaches it

The scheduled workflow on `main` labels open pull requests about every 15 minutes.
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
  the change or fix its inputs; create all three repository labels before merging this
  workflow to `main`, or runs fail until the labels exist.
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
