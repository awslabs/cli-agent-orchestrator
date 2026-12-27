# cao-account-quotas

`cao-account-quotas` is a CAO event plugin that adds one read-only MCP tool, `get_account_quotas`. The tool reports how much quota is left on the accounts that your agent CLIs are logged in to. A supervisor can call it before it assigns a task, and choose a provider that still has room.

The tool asks the installed CLIs for these numbers. It sends no prompt, opens no login file and changes nothing in the accounts. The CLIs can renew their own login and write their own logs. The answer has one entry for each provider. An example with made-up values:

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

## Requirements

At least one of these programs, on the `PATH` of the MCP server and logged in to an account. An API key has no such quotas.

| `provider` | Program | Tested version |
| --- | --- | --- |
| `claude_code` | `claude` | 2.1.358 |
| `codex` | `codex` | 0.180.0 |
| `antigravity_cli` | `agy` | 1.6.4 |
| `copilot_cli` | `copilot` | 1.0.129 (protocol and error response only) |

### GitHub Copilot CLI

The tool calls the experimental [`account.getQuota`](https://github.com/github/copilot-sdk/blob/82226c0df8d1eef20b38c42a00b46869c9f3e6cc/nodejs/src/generated/rpc.ts#L62042-L62050) method for the CLI's default account. It reports only the included `premium_interactions` allowance. The `models` field names that allowance. A value of 0 means none of it remains. Billing rules and other limits can still affect whether Copilot accepts work. The tool does not estimate a request count or cost.

The tool uses the [quota meters](https://github.com/github/copilot-sdk/blob/82226c0df8d1eef20b38c42a00b46869c9f3e6cc/nodejs/src/generated/session-events.ts#L8952-L8977) for each premium window. It reports `week` or `monthly` for known windows and `unknown` otherwise. If the CLI omits a reset time, `resets_at` is `null`.

Only older responses without `meters` use the [monthly snapshot](https://github.com/github/copilot-sdk/blob/82226c0df8d1eef20b38c42a00b46869c9f3e6cc/nodejs/src/generated/rpc.ts#L11184-L11240). If one premium window is unlimited, the tool still reports every finite limit, including zero. If a limit is unreadable, the Copilot entry has an `error` and no partial result.

If all premium meters or the older snapshot explicitly report an unlimited allowance, `quotas` is empty. The `error` field carries the notice `Copilot CLI reported an unlimited premium allowance`. Shared limits can still apply.

## Install

The plugin must be in the environment of `cao-mcp-server`. From the repository root, inside the CAO development virtual environment:

```bash
uv pip install -e examples/integrations/plugins/cao-account-quotas
```

If you use CAO as a global `uv` tool, follow steps 1 to 3 of the [add-on guide](../../../../docs/setup/add-ons.md). In step 3, use the command below. Set `CAO_SOURCE` to the original CAO requirement with its extras, and `QUOTAS_PLUGIN` to the absolute path of this folder. Repeat each existing `--with` or `--with-editable` argument, because `uv` keeps only the arguments of the last command.

```bash
uv tool install --reinstall "$CAO_SOURCE" --with "$QUOTAS_PLUGIN"
```

A profile that starts `cao-mcp-server` with `uvx` has an environment of its own. In its `args`, add `"--with"` and the absolute path of this folder before `"cao-mcp-server"`.

CAO loads plugins when an MCP server starts, so start a new CAO session after the installation. To check it, ask the agent to call `get_account_quotas`. The same tool is on `cao-ops-mcp-server`.

To remove the plugin, run `uv pip uninstall cao-account-quotas`. For the global `uv` tool, run the same install command without `--with "$QUOTAS_PLUGIN"`.

## Use in a supervisor profile

Paste this into the profile of your supervisor:

> Before you assign or hand off a task, call `get_account_quotas`. If `error` says `Copilot CLI reported an unlimited premium allowance`, keep Copilot eligible. Shared limits can still apply. Skip a provider with any other error or too little left in a window that counts for the task. From the rest, choose the provider that fits the task.

CAO takes the provider of a worker from its agent profile, so the supervisor needs a worker profile for each provider. The [cross-provider example](../../../basics/cross-provider/README.md) has such profiles and shows how to write your own.

## Limits

- No program promises a stable form of these answers, so an update can break its reader. The account then has an `error`.
- The tool sees only the logins of this machine.
- The percentages and reset times go to the model that calls the tool.
- A good value is no promise that the provider accepts work.
- Each terminal keeps numeric readings for 5 minutes, even after an account switch. The tool checks entries with an `error` again on the next call, including the unlimited notice.

## Note

This plugin is provided as an example to demonstrate a plugin use case and implementation. It is not expected to be actively maintained. Users are encouraged to take the implementation as a starting point and build on it for their own use cases.
