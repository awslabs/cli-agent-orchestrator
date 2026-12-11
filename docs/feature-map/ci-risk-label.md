# CI risk label

## What exists

`scripts/risk_label.py` classifies changed paths and addition/deletion counts. Only
paths owned by `.github/CODEOWNERS` produce `risk: high`; unowned sensitive paths or
large changes produce `risk: medium`. The label is informational, never a required
check or a merge blocker. See [the CI guide](../../DEVELOPMENT.md#informational-pr-risk-label).

## How a user reaches it

Run the script directly with a JSON array on stdin. No workflow applies the label yet;
see [issue #1350](https://github.com/awslabs/cli-agent-orchestrator/issues/1350) for the planned integration.

## How to drive it

```bash
printf '%s\n' '[{"path":"README.md","additions":1,"deletions":0}]' | python3 scripts/risk_label.py
```

The output starts with `{"label": "risk: low", "rules": []}`, followed by
`risk: low (no rules matched)`.

## What usually lies

- Symptom: `risk: high` looks like an approval. Cause: only CODEOWNERS ownership
  raises risk to high (`scripts/risk_label.py:149`, `scripts/risk_label.py:162`).
  Fix: check `.github/CODEOWNERS` and obtain the required review separately.
- Symptom: a huge lockfile diff shows no `large_lines` or `large_files` rule.
  Cause: lockfiles are excluded from size counts (`scripts/risk_label.py:155`).
  Fix: review its dependencies rule separately (`scripts/risk_label.py:34`,
  `scripts/risk_label.py:150`).
