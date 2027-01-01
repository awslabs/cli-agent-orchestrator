# Where CAO stores data, and whose data it is

One line per database table, and one per file or folder in CAO's home. The list says what each
store looks like today and what would matter if one installation served several people or
organisations. CAO's tests read this inventory to check storage and migration coverage.

`test/test_data_store_list.py` compares it with the code. **If you add a table, add its line here:**
copy the line of a similar table and change it. "Not decided" is a good answer if the reason says
what is open. If you remove or rename a table, do the same with its line.

For #775, a new table with Organisation `yes` also needs an ownership migration decision.
`test/clients/test_owner_columns.py` checks the migration's table lists and the reasons in
`EXCEPTIONS`.

A table with Key changes `yes` needs an owner-scoped rebuild in `_OWNER_KEY_DEFINITIONS`
or an explanation of how its key becomes internal. The workflow run tables keep their
stored keys in `_OWNER_ROOT_TABLES` and `_OWNER_CHILD_TABLES`. Backlog children keep their
workplace key and are covered by `BACKLOG_CHILD_TENANT_TABLES` and the existing-column
backfill for `backlog_items`.

| Column | Meaning | Allowed |
|---|---|---|
| Organisation | Would a row have to say which organisation it belongs to? | `yes`, `no`, `not decided` |
| Owner | Whose is it? `own`: the row itself would have to say it. `from`: it belongs to something in another store, which exists as long as the row does and says it. `none`: it is about the installation | `own`, `from <store in this list>`, `none`, `not decided` |
| Key changes | Does the primary key or a unique rule hold something that two owners could both have, such as a chosen name or a copy of one? For files: does the path? `yes` doesn't say how to solve it: if the table where the name is chosen got an internal id, tables that only copy the name could keep their shape | `yes`, `no`, `not decided` |
| Reason | Why, in a few words | text |

## Tables

Backlog references that use the workplace name store its `slug`. Version 2 also adds a separate `name` column to the workplace.

| Table | Organisation | Owner | Key changes | Reason |
|---|---|---|---|---|
| `backlog_acceptances` | yes | from `backlog_workplaces` | yes | Who accepted an item. The key holds the workplace name, which a person chooses |
| `backlog_attempts` | yes | from `backlog_workplaces` | yes | Work on an item. The key holds the workplace name |
| `backlog_component_schema` | no | none | no | Version numbers of the backlog tables |
| `backlog_conductors` | yes | from `backlog_workplaces` | yes | The agent that leads a workplace. The key is the workplace name |
| `backlog_dependencies` | yes | from `backlog_workplaces` | yes | Which item waits for which. The key holds the workplace name |
| `backlog_github_facts` | yes | from `backlog_workplaces` | yes | What GitHub said about a source. The key holds the workplace name |
| `backlog_group_approvals` | yes | from `backlog_workplaces` | yes | Approved groups of items. The key holds the workplace name |
| `backlog_history` | yes | from `backlog_workplaces` | no | Events of a workplace, with a running number and a random id |
| `backlog_holds` | yes | from `backlog_workplaces` | yes | Items on hold: for a person, another item or something on GitHub. The key holds the workplace name |
| `backlog_items` | yes | from `backlog_workplaces` | yes | The key holds the workplace slug. Version 2 fills `tenant_id` from the workplace and leaves the unused `owner_id` untouched |
| `backlog_projection` | yes | from `backlog_workplaces` | yes | Computed state of an item. The key holds the workplace name |
| `backlog_request_outcomes` | yes | from `backlog_workplaces` | yes | Answers to requests. The key holds the workplace name |
| `backlog_requests` | yes | from `backlog_workplaces` | yes | Requests to change a backlog. A unique rule holds the workplace name |
| `backlog_schema` | no | none | no | Version number of the backlog tables |
| `backlog_sources` | yes | from `backlog_workplaces` | yes | Where items come from. The key holds the workplace name |
| `backlog_wake_episodes` | yes | from `backlog_workplaces` | yes | When an item became ready. The key holds the workplace name |
| `backlog_wake_items` | yes | from `backlog_workplaces` | yes | Items named in a wake-up. The key holds the workplace name |
| `backlog_wake_workplace` | yes | from `backlog_workplaces` | yes | Wake-up state of a workplace. The key is the workplace name |
| `backlog_wakes` | yes | from `backlog_workplaces` | yes | Record of wake-ups for an agent, also of dry runs that sent nothing. The key holds the workplace name |
| `backlog_workplaces` | yes | own | yes | A person chooses the workplace slug. Version 2 fills `tenant_id` and `owner_principal_id` and keeps the slug as the key |
| `cao_events` | yes | own | no | Event journal. Version 2 fills `tenant_id` and `owner_principal_id` for ordinary events. `store.gap` and `store.pruned` rows belong to the installation and stay unowned |
| `cao_schema_migration_backups` | no | none | no | Where the schema runner put the backup it took before each upgrade |
| `cao_schema_migrations` | no | none | no | Which schema versions were applied to the database, and when |
| `decision_records` | yes | own | no | Model and routing decisions; they outlive the terminal |
| `delegation_edges` | yes | own | no | Which agent gave work to which |
| `ephemeral_agents` | yes | own | no | Temporary agents. CAO makes the name. `owner_id` is a terminal or a workflow step, not a person |
| `flows` | yes | own | yes | Scheduled flows; a person chooses the name that is the key |
| `handoff_results` | yes | own | no | Answers of handoffs; the row can exist without a terminal |
| `idempotency_keys` | yes | own | yes | Retry keys. Two owners who send the same request with the same key would share one terminal |
| `inbox` | yes | own | no | Messages. Sender and receiver can have different owners |
| `installation` | no | none | no | Holds the installation mode and the ids of the local tenant and principal. |
| `kept_terminals` | yes | from `terminals` | no | Finished agents kept for a while; deleted together with the terminal |
| `launch_records` | yes | own | no | One row per launch; it outlives the terminal, so it can't borrow the owner from there |
| `launch_status_events` | yes | own | no | Status history outlives the terminal it names, and a launch record can be missing |
| `membership` | yes | none | no | A principal's role and access state in one tenant. The row governs access and has no resource owner. The upgrade seeds the local admin. |
| `memory_briefing_records` | yes | own | no | What memory a worker got. The row outlives the terminal it names |
| `memory_mentions` | yes | from `memory_metadata` | yes | Names found in a note's text. Belongs to the native note with the same scope, scope id and key, which are in the key; notes in a vault have none |
| `memory_metadata` | yes | own | yes | Index of memory notes; a caller chooses the key |
| `memory_relationships` | yes | own | yes | Links between notes; the unique rule holds the keys of both |
| `memory_usage_events` | yes | own | no | Which notes agents opened. Rows that count lost receipts have no terminal and belong to nobody |
| `memory_usage_notes` | yes | from `memory_usage_events` | no | The notes named by one of those events |
| `memory_write_events` | yes | own | no | What a worker stored. The row outlives the terminal it names |
| `needs_you_record` | yes | own | yes | What waits for a person. Only one open row per kind and subject, and a subject can be a plan id |
| `principal` | no | none | no | A person has one installation-wide id. The upgrade seeds the local principal. |
| `project_aliases` | yes | own | yes | Other names of a project; two owners can work on the same project |
| `session_incarnations` | yes | own | yes | A person can choose the session name that is the key |
| `spawn_edges` | yes | from `launch_records` | no | How an agent was started. At most one row per launch, never one without a launch |
| `task_assignment_acceptances` | yes | from `tasks` | no | Who accepted a report |
| `task_baselines` | yes | from `tasks` | no | State of the checked files when a task was assigned |
| `task_events` | yes | from `tasks` | no | History of a task |
| `tasks` | yes | own | no | Version 2 fills `tenant_id` and `owner_principal_id`. `owner` is the calling agent's label |
| `tenant` | no | none | no | The organisation record itself, identified by its own id. The upgrade seeds the local tenant. |
| `terminals` | yes | own | no | Running agents |
| `vault_exclusion` | not decided | not decided | not decided | Notes that a person removed. The key holds vault, scope and note key. Open: does a vault belong to a person or to the installation? |
| `vault_finding` | not decided | not decided | not decided | Problems found in a vault. The id is computed from the check, which starts from the vault's id. Same open question |
| `vault_migration_receipt` | not decided | not decided | not decided | Notes that moved into a vault. The id is computed from vault, scope and note key. Same open question |
| `vault_note` | not decided | not decided | not decided | Index of the notes in a vault. Unique by vault, scope and note key, and by vault and path. Same open question |
| `vault_note_alias` | not decided | not decided | not decided | Earlier paths of notes. The key holds vault and path. Same open question |
| `vault_recall_counter` | not decided | not decided | not decided | Counters. The key holds the vault. Same open question |
| `workflow_index` | yes | own | yes | List of the workflow files; the key is the workflow's name |
| `workflow_outcomes` | yes | own | no | Results that agents reported |
| `workflow_plan_approval` | yes | own | yes | The key is computed from the plan, so the same plan of two owners would share one approval |
| `workflow_plan_request` | yes | own | yes | Plans that wait for approval; same key as `workflow_plan_approval`, and both must change together |
| `workflow_run` | yes | own | yes | A caller can choose the run id that is the key |
| `workflow_run_event` | yes | from `workflow_run` | yes | Events of a run. The key holds the run id, which a caller can choose |
| `workflow_run_seq` | yes | from `workflow_run` | yes | Highest event number given out in a run, even if that event was never written. The key is the run id |
| `workflow_run_step` | yes | from `workflow_run` | yes | Steps of a run. The key holds the run id |

## Files and folders

Paths are relative to CAO's home (`CAO_HOME_DIR`). **This part is checked less than the tables.** No
single place in the code names every file. The test checks two things:

- each path constant in `constants.py` that lies in CAO's home has a line here;
- each constant in the column "Named by" still points to the path in its line.

It doesn't notice a new file whose path is put together inside a function or in another module. "-"
means that such code names the path, and that nobody checks the line. So please add those by hand.
Folders of other programs outside CAO's home, such as `~/.kiro/agents`, are not in the list.

| Store | Organisation | Owner | Key changes | Named by | Reason |
|---|---|---|---|---|---|
| `.env` | no | none | no | `constants.CAO_ENV_FILE` | The operator's variables for the installation |
| `act` | yes | own | yes | - | A person's rules for outward actions, and the confirmation of them, in one folder per workplace. The person chooses the name that is the folder; `backlog_workplaces` need not have it |
| `agent-context` | yes | not decided | yes | `constants.AGENT_CONTEXT_DIR` | Copies of installed profiles, named after the profile. Open: is it the person who installed it, or the profile's owner? The profile can be custom or built in |
| `agent-plugin-data` | not decided | not decided | not decided | `constants.AGENT_PLUGIN_DATA_DIR` | What plugins store. Open: one folder per plugin, or per plugin and owner? |
| `agent-plugins` | no | none | no | `constants.AGENT_PLUGINS_DIR` | Plugins that the operator installed for everybody |
| `agent-store` | yes | own | yes | `constants.LOCAL_AGENT_STORE_DIR` | Custom profiles; a person chooses the file name |
| `config.json` | no | none | no | `services.config_service.LEGACY_CONFIG_FILE` | Old settings file, read once |
| `db` | no | none | no | `constants.DB_DIR` | Folder of the database |
| `db/cli-agent-orchestrator.db` | no | none | no | `constants.DATABASE_FILE` | The database; its tables are listed above |
| `db/decision-hash.key` | no | none | no | - | Secret of the installation for hashing messages in `decision_records` |
| `decisions-egress.lock` | no | none | no | `decisions.egress.EGRESS_LOCK_FILE` | Lock |
| `decisions.halt` | no | none | no | `decisions.egress.HALT_FILE` | The operator's stop switch |
| `ephemeral` | yes | from `ephemeral_agents` | no | `services.ephemeral_service.EPHEMERAL_DIR` | Temporary agents: `live/` and `audit/`. CAO makes the names |
| `ephemeral/kiro` | yes | from `terminals` | no | - | Work folders of Kiro agents, by terminal id |
| `ephemeral/kiro-probe` | no | none | no | - | Home in which CAO tests what Kiro can do |
| `fifos` | yes | from `terminals` | no | `constants.FIFO_DIR` | Pipes with the output of running agents |
| `flows` | yes | own | yes | - | Flow files; the file name comes from the flow's name |
| `graph-exports` | yes | own | yes | `constants.GRAPH_EXPORT_ROOT_DEFAULT` | Exported graphs; the caller chooses the path |
| `grok/terminals` | yes | from `terminals` | no | - | Work folders of Grok agents |
| `locks` | no | none | no | `constants.LOCK_DIR` | Locks, named by a hash |
| `logs` | no | none | no | `constants.LOG_DIR` | The server's own logs. The folders below belong to agents |
| `logs/terminal` | yes | not decided | no | `constants.TERMINAL_LOG_DIR` | Output captured from an agent's terminal; some can be missing. Open: where does the owner come from? The file is named by terminal id and outlives the terminal |
| `logs/vibe` | yes | not decided | no | - | Session records of Vibe agents. Same open question as `logs/terminal` |
| `memory` | yes | own | yes | `constants.MEMORY_BASE_DIR` | The notes; a caller chooses the key that is the file name |
| `memory/logs/memory` | yes | own | no | - | Who changed which note; one file per day for everybody, so each line needs the owner |
| `memory-dream` | not decided | not decided | no | - | Copies of the database and notes for a dry run. Open: the operator starts it, but it holds everybody's notes |
| `providers/kimi_code` | yes | from `terminals` | no | - | Work folders of Kimi agents |
| `providers/minimax_code` | yes | from `terminals` | no | - | Work folders of MiniMax agents |
| `remote` | no | none | no | - | Boxes that the person at this computer can reach |
| `runner-hub.json` | not decided | none | no | - | On a server with the `remote` backend: its cao-runners, the sessions each claims, and the terminals still to be reaped, kept across a restart. Open: runners belong to the operator today; with several organisations, would each have its own? |
| `runner-ready` | no | none | no | - | On a cao-runner: exists while it is connected to the server, for a readiness probe. Holds the runner's id |
| `server.lock` | no | none | no | `utils.server_lock.SERVER_LOCK_FILE` | Lock |
| `settings.json` | no | none | no | `services.settings_service.SETTINGS_FILE` | The operator's settings for the installation |
| `skills` | yes | own | yes | `constants.SKILLS_DIR` | Skills; the folder name is the skill's name. CAO also puts its own skills here, which belong to nobody |
| `tmp` | yes | from `terminals` | no | - | Prompts and tool settings of running agents, by terminal id |
| `workflow-script-scratch` | yes | from `workflow_run` | yes | `constants.WORKFLOW_SCRIPT_SCRATCH_DIR` | Scripts of running workflows; the file name holds the run id |
| `workflows` | yes | own | yes | `constants.WORKFLOW_SPEC_DIR` | Workflow files; a person chooses the name |
