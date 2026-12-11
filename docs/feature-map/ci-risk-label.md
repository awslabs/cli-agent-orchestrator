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

- A `risk: high` label means an owned path, not an approved review. Check the
  actual `.github/CODEOWNERS` file; the classifier reads it at run time.
- Large lockfile diffs do not contribute to the 800-line or 40-file thresholds,
  but dependency changes still match the `dependencies` medium rule.
