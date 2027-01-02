# Updating CAO

## What exists

`cao update` reads uv's tool receipt to choose an upgrade or print local-install
reinstallation guidance. Local guidance carries recorded `--with` requirements;
if their source cannot be reconstructed, it names the receipt instead of
silently dropping extras. See [updating](../updating.md).

## How a user reaches it

Run `cao update` from a uv tool install. A local directory, wheel or editable
source prints guidance rather than changing the installed tool.

## How to drive it

Do not upgrade the installed tool just to check this path. Run the mocked
receipt cases instead:

```bash
CAO_API_PORT=1 CAO_TUI_AUTOBUILD=0 uv run --no-sync pytest test/cli/commands/test_update_cmd.py -k local_hint_ -q -p no:cacheprovider --no-cov
```

Expect the selected receipt tests to pass. They mock uv subprocess execution.

## What usually lies

- A local-install hint can look copyable while dropping deciders: the
  `--with` values must be reconstructed from `[tool].requirements`
  (`src/cli_agent_orchestrator/cli/commands/update.py`, `_unpin_args`).
- A recorded git `?rev=` is not a source to paste into uv: the hand-finish
  form uses `git+<url>@<ref>` (`_hand_finish_args` in the same module).
