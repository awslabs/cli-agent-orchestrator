"""Closed lists from Claude Code's documentation, for ``claude_filter``.

https://code.claude.com/docs/en/monitoring-usage.md, tools-reference.md and hooks.md, 30 Dec 2026.
A value that is not listed here is stored as ``other``: it could be somebody's text.
"""

import errno

EVENTS = frozenset("""user_prompt assistant_response tool_result api_request api_error api_refusal
api_request_body api_response_body tool_decision safety_event permission_mode_changed auth
mcp_server_connection internal_error plugin_installed plugin_loaded skill_activated at_mention
api_retries_exhausted hook_registered hook_execution_start hook_execution_complete
hook_plugin_metrics compaction subagent_completed feedback_survey retention_sweep
managed_settings_resolved""".split())

TOOLS = frozenset(
    """Agent Artifact AskUserQuestion Bash CodeHost CronCreate CronDelete CronList Edit
EndConversation EnterPlanMode EnterWorktree ExitPlanMode ExitWorktree Glob Grep ListAgents
ListConnectors ListMcpResourcesTool ListPlugins ListSkills LSP McpEvents Monitor NotebookEdit
PowerShell PushNotification Read ReadMcpResourceTool ReadNotifications RemoteTrigger REPL
ReportFindings ScheduleWakeup SearchMcpRegistry SearchPlugins SearchSkills SendFeedback SendMessage
SendUserFile SendUserMessage ShareOnboardingGuide Skill SubagentHandback SuggestConnectors
SuggestPluginInstall SuggestSkills Task TaskCreate TaskGet TaskList TaskOutput TaskStop TaskUpdate
TodoWrite ToolSearch WaitForMcpServers WebFetch WebSearch Workflow Write mcp_tool skill_tool
dynamic_tool other_tool""".split()
)

HOOKS = frozenset("""SessionStart Setup UserPromptSubmit UserPromptExpansion PreSkillShellCommand
PreToolUse PermissionRequest PermissionDenied PostToolUse PostToolUseFailure PostToolBatch
Notification MessageDisplay SubagentStart SubagentStop TaskCreated TaskCompleted Stop StopFailure
Interrupt TeammateIdle InstructionsLoaded ConfigChange CwdChanged DirectoryAdded FileChanged
WorktreeCreate WorktreeRemove PreCompact PostCompact PreModelSwitch PostModelSwitch Elicitation
ElicitationResult SessionEnd""".split())

QUERY_SOURCES = frozenset(
    """repl_main_thread compact sdk model_validation quota_check verify_api_key
main subagent auxiliary plugin_model_complete plugin_model_classify generate_session_title""".split()
)
# Observed in Claude Code 2.1.358 on Bedrock. The public event reference omits the field.
CACHE_OUTCOMES = frozenset({"cold", "hit"})

# ``error_type`` is a class, or a class and a system error: ``Error:ENOENT``.
ERRORS = frozenset("""Error ShellError TypeError SyntaxError RangeError ReferenceError AbortError
TimeoutError""".split())
ERROR_CODES = frozenset(errno.errorcode.values()) | {"ENOTFOUND"}

# Documented fields that hold content or say who and where. When they are left out, their names are
# shown. All other fields that are left out are counted.
NOT_KEPT = frozenset("""agent.name app.entrypoint body client.platform command_name error
error_category error_code error_name hook_definitions hook_matcher hook_name host.id host.name
marketplace.name message.id organization.id plugin.name plugin.version prompt prompt_text reason_code
response server_name skill.name terminal.type tool_input tool_parameters user.account_id
user.account_uuid user.email user.id vcs.owner.name vcs.ref.head.revision vcs.repository.name
vcs.repository.url.full workflow.name workspace.host_paths""".split())
