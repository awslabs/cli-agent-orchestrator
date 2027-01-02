# cao-account-quotas

`cao-account-quotas` is a CAO event plugin that adds two read-only MCP tools.

- `get_account_quotas` reports how much quota each agent CLI account has left.
- `rank_profiles_by_quota` suggests an order for worker profiles that fit a task. The supervisor chooses the worker.

Both tools ask the installed CLIs for quota data. They send no prompt, open no login file and change nothing in the accounts. The CLIs can renew their own login and write their own logs.

## Read account quotas

`get_account_quotas()` returns one entry for each supported provider. Here is one example with made-up values.

```json
{
  "provider": "claude_code",
  "read_at": "2030-01-01T02:10:00Z",
  "quotas": [
    {"window": "5h", "models": "all", "percent_left": 60.0, "resets_at": "2030-01-01T05:00:00Z"},
    {"window": "week", "models": "all", "percent_left": 35.0, "resets_at": "2030-01-04T00:00:00Z"}
  ],
  "held_resets": null,
  "error": null
}
```

`models` names the scope of the quota, such as `all`, a group of models or a specific allowance. `held_resets` is the number of resets that you can still redeem, only for Codex. If an account cannot be read, `error` says why and `quotas` is empty.

## Rank worker profiles

Pass the profile names in your preferred order. For example, `rank_profiles_by_quota(profiles=["writer", "editor"])` could return this made-up answer.

```json
[
  {"profile": "editor", "provider": "codex", "suggested": true, "reason": "all (week) has 35% left for 72 h (0.486%/h)"},
  {"profile": "writer", "provider": "claude_code", "suggested": false, "reason": "all (5h) has 4% left (below 10%)"}
]
```

The tool reads only the accounts these profiles need. A model group has room if each of its windows meets the minimum. Set `min_percent_left` to a number from 1 to 100. The default of 10% is a judgment call. It does not measure what a task needs.

Windows that cover `all` models decide whether the account has room. Without them, one model group with room is enough. The reason names every group below the minimum. A window that has already reset counts as full.

For each group with room, the tool takes the window that resets last. It divides the percentage left in that window by the hours until reset. The `all` group sets the rate if present. Otherwise the tool uses the highest rate among groups with room. An unlimited allowance or a group with no known future reset has a rate of zero. If another window has no reset time, the group also gets a rate of zero when that window is longer or either length is unknown.

Suggestions come first, highest rate first. Ties keep your order. The other profiles follow in your order. If CAO finds no provider, the entry has `provider: null`. If the quota is unknown, the reason says why. Neither case gets a suggestion.

## Requirements

At least one of these programs, on the `PATH` of the MCP server and logged in to an account. An API key has no such quotas.

| `provider` | Program | Tested version |
| --- | --- | --- |
| `claude_code` | `claude` | 2.1.358 |
| `codex` | `codex` | 0.180.0 |
| `antigravity_cli` | `agy` | 1.6.4 |
| `copilot_cli` | `copilot` | 1.0.129 (protocol and error response only) |

### GitHub Copilot CLI

The reader passes `--config-dir ~/.copilot` to use the same configuration directory as CAO's Copilot workers.

The tool calls the experimental [`account.getQuota`](https://github.com/github/copilot-sdk/blob/82226c0df8d1eef20b38c42a00b46869c9f3e6cc/nodejs/src/generated/rpc.ts#L62042-L62050) method for the CLI's default account. It reports only the included `premium_interactions` allowance. The `models` field names that allowance. A value of 0 means none of it remains. Billing rules and other limits can still affect whether Copilot accepts work. The tool does not estimate a request count or cost.

The tool uses the [quota meters](https://github.com/github/copilot-sdk/blob/82226c0df8d1eef20b38c42a00b46869c9f3e6cc/nodejs/src/generated/session-events.ts#L8952-L8977) for each premium window. It reports `week` or `monthly` for known windows and `unknown` otherwise. If the CLI omits a reset time, `resets_at` is `null`.

Only older responses without `meters` use the [monthly snapshot](https://github.com/github/copilot-sdk/blob/82226c0df8d1eef20b38c42a00b46869c9f3e6cc/nodejs/src/generated/rpc.ts#L11184-L11240). If one premium window is unlimited, the tool still reports every finite limit, including zero. If a limit is unreadable, the Copilot entry has an `error` and no partial result.

If all premium meters or the older snapshot explicitly report an unlimited allowance, `quotas` is empty. The `error` field carries the notice `Copilot CLI reported an unlimited premium allowance`. Shared limits can still apply.

## Install

The plugin must be in the environment of `cao-mcp-server`. From the repository root, inside the CAO development virtual environment:

```bash
uv pip install -e examples/integrations/plugins/cao-account-quotas
```

If you use CAO as a global `uv` tool, follow steps 1 to 3 of the [add-on guide](../../../../docs/setup/add-ons.md). Skip the Discord baseline check in step 1 and, in step 3, replace `cao-discord` with `cao-account-quotas` in the receipt check and `discord` with `account_quotas` in the `cao.plugins` entry point check.

In step 3, use the command below. Set `CAO_SOURCE` to the original CAO requirement with its extras, and `QUOTAS_PLUGIN` to the absolute path of this folder. Repeat each existing `--with` or `--with-editable` argument, because `uv` keeps only the arguments of the last command.

```bash
uv tool install --reinstall "$CAO_SOURCE" --with "$QUOTAS_PLUGIN"
```

A profile that starts `cao-mcp-server` with `uvx` has an environment of its own. In its `args`, add `"--with"` and the absolute path of this folder before `"cao-mcp-server"`.

CAO loads plugins when an MCP server starts, so start a new CAO session after the installation. To check it, ask the agent to call `get_account_quotas`. Both tools are also on `cao-ops-mcp-server`.

To remove the plugin, run `uv pip uninstall cao-account-quotas`. For the global `uv` tool, run the same install command without `--with "$QUOTAS_PLUGIN"`.

## Use in a supervisor profile

Paste this into the profile of your supervisor.

> Before you assign or hand off a task, call `rank_profiles_by_quota` with the profiles that fit the task. Use the first suggestion whose reason does not say that the worker's model has no room. If there is none, tell the user the reasons and ask how to proceed.

CAO takes the provider of a worker from its agent profile, so the supervisor needs a worker profile for each provider. The [cross-provider example](../../../basics/cross-provider/README.md) has such profiles and shows how to write your own.

## Reading history

Both tools append successful readings and unlimited allowance notices to `$CAO_HOME_DIR/account-quotas/readings.jsonl` (by default `~/.aws/cli-agent-orchestrator/account-quotas/readings.jsonl` when `CAO_HOME_DIR` is unset), one JSON object per line. Each write sets the directory to `0700` and the file (plus its `readings.jsonl.lock` lock file) to `0600`. If the plugin cannot read or write the file, both tools can still use memory and query the CLIs.

Each stored record includes a one-way SHA-256 `account_key` derived from the user ID and the provider's account-selecting environment variables (never raw paths or tokens). MCP servers that share this file reuse the last valid reading for up to 5 minutes only when both `provider` and `account_key` match, scanning backwards from the end of the file. They skip damaged lines and reject future readings.

When `readings.jsonl` exceeds 1 MiB, the plugin trims it to roughly the newest 512 KiB of complete lines under `readings.jsonl.lock` using atomic replacement.

## Limits

- No program promises a stable form of these answers, so an update can break its reader. The account then has an `error`.
- The order favors quota that expires faster. Percentages on different accounts cannot tell you which account can do more work.
- The tool does not know which model a worker will use.
- If a sandbox hides an installed profile from the MCP server, as Kiro CLI can with `"sandbox": true`, the tool finds no provider for it.
- The tool sees only the logins of this machine. A worker on another host can have a different quota.
- The tool checks the login each CLI uses in the MCP server's environment. A worker profile may use another login or an API key.
- The percentages and reset times go to the model that calls the tool.
- A good value is no promise that the provider accepts work.
- Servers share readings through the history file when `provider` and `account_key` match. Switching logins inside the same CLI config directory can still reuse a reading for up to 5 minutes. Two servers starting at the same time can both query the same CLI. Each server keeps failed readings only in memory for 1 minute. The file is trimmed to roughly 512 KiB after passing 1 MiB. You can still archive or delete it.

## Note

This plugin is provided as an example to demonstrate a plugin use case and implementation. It is not expected to be actively maintained. Users are encouraged to take the implementation as a starting point and build on it for their own use cases.
