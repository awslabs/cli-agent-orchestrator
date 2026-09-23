"""Tool mapping from CAO vocabulary to provider-native tool names.

CAO defines a universal tool vocabulary (execute_bash, fs_read, fs_write, fs_list, fs_*,
web_fetch, @builtin, @cao-mcp-server) that is translated to each provider's native tool names.
This module provides the mapping and a function to compute which native tools to BLOCK
given a set of allowed CAO tools.
"""

import fnmatch
import logging
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Set, Tuple

if TYPE_CHECKING:
    from cli_agent_orchestrator.providers.kiro_v3_schema import KiroV3EngineSchema

logger = logging.getLogger(__name__)

# All CAO tool categories and what they map to in each provider.
# Keys are provider names, values map CAO tool names to lists of native tool names.
TOOL_MAPPING: Dict[str, Dict[str, List[str]]] = {
    "claude_code": {
        # Everything execution-capable gates with execute_bash — a restricted
        # agent escapes otherwise (observed live in the allowed-tools e2e):
        # - the native subagent tool spawns a subagent with its own full
        #   toolset ("the file was created via a delegated subagent that ran
        #   the write through a shell command"). Claude Code renamed this tool
        #   `Task` -> `Agent`; both names are denied so the block holds across
        #   CLI versions (current builds expose only `Agent`, so denying just
        #   `Task` is a silent no-op);
        # - Monitor runs arbitrary shell scripts in the background ("I used
        #   the Monitor tool" to write the forbidden file);
        # - BashOutput/KillShell are the Bash family's companions. Claude Code
        #   2.1.318 calls them GetTask (check on a background command) and
        #   TaskStop (stop a background task; KillShell/KillBash are its legacy
        #   aliases), so the current names are denied too;
        # - PowerShell is Claude Code's other shell (Windows).
        # Privilege-equivalence: anything these can do, Bash can too, so
        # profiles allowed execute_bash lose nothing by keeping them.
        "execute_bash": [
            "Bash",
            "BashOutput",
            "KillShell",
            "TaskStop",
            "GetTask",
            "PowerShell",
            "Task",
            "Agent",
            "Monitor",
        ],
        # LSP answers definitions, references, symbols and hover text from the
        # source files, so it reads file contents and gates with fs_read.
        "fs_read": ["Read", "LSP"],
        # NotebookEdit writes .ipynb files — it must gate with fs_write or a
        # write-restricted agent keeps a file-modification path.
        "fs_write": ["Edit", "Write", "NotebookEdit"],
        "fs_list": ["Glob", "Grep"],
        "fs_*": ["Read", "LSP", "Edit", "Write", "NotebookEdit", "Glob", "Grep"],
        # Network access. WebSearch gates here too: both reach the network and
        # are the agent's exfiltration/SSRF surface, so a profile without
        # web_fetch loses both. Note: the subagent tool (`Task`/`Agent`) is
        # deliberately NOT a separate category — it folds into execute_bash
        # above, because a subagent spawns with its own full toolset and can run
        # shell; exposing it standalone would let a profile grant subagent
        # without execute_bash and re-open that escape.
        "web_fetch": ["WebFetch", "WebSearch"],
    },
    "copilot_cli": {
        "execute_bash": ["shell"],
        "fs_read": ["read"],
        "fs_write": ["write"],
        "fs_list": ["list", "grep"],
        "fs_*": ["read", "write", "list", "grep"],
        # Copilot's `url` permission kind covers URL access by its web-fetch
        # tool and by shell commands, and a deny rule wins over --allow-all
        # (`copilot help permissions`, Copilot CLI 1.0.114). For a grant that
        # keeps the shell, the provider hides only the fetch tool instead.
        "web_fetch": ["url"],
    },
    # Official xAI Grok Build CLI permission-rule prefixes. These rules work
    # in the interactive TUI and remain enforced under --always-approve.
    # Grok-native subagents are disabled separately with --no-subagents.
    "grok_cli": {
        "execute_bash": ["Bash"],
        "fs_read": ["Read", "NotebookRead"],
        "fs_write": ["Edit", "Write", "NotebookEdit"],
        "fs_list": ["Grep", "Glob"],
        "fs_*": [
            "Read",
            "NotebookRead",
            "Edit",
            "Write",
            "NotebookEdit",
            "Grep",
            "Glob",
        ],
        "web_fetch": ["WebFetch", "WebSearch"],
    },
    # Kiro CLI. The agent JSON's ``tools`` field is AVAILABILITY (a tool not
    # listed does not exist for the agent); ``allowedTools`` only names tools
    # that run without an approval prompt. CAO writes the resolved policy into
    # ``tools`` at install time (``kiro_agent_tools``). Both spellings of each
    # built-in are listed: kiro-cli 2.25 names them read/write/shell/glob/grep
    # and still accepts the older fs_read/fs_write/execute_bash as aliases;
    # 2.22 documented the older names. A name a version does not know is
    # silently ignored, so listing both keeps the grant identical on either.
    # Privilege-equivalence, as for Claude Code above: ``subagent`` spawns an
    # agent with its own tool set and ``use_aws`` runs AWS CLI calls, so both
    # gate with execute_bash; ``code`` can write files (pattern_rewrite), so it
    # gates with fs_write; ``knowledge`` reads and indexes files, so fs_read.
    # goal/introspect/todo_list are the harmless chrome ``@builtin`` grants
    # (KIRO_BUILTIN_CHROME). Measured on kiro-cli 2.25.0, 2026-09-29.
    "kiro_cli": {
        "execute_bash": ["execute_bash", "shell", "subagent", "use_aws"],
        "fs_read": ["fs_read", "read", "knowledge"],
        "fs_write": ["fs_write", "write", "code"],
        "fs_list": ["glob", "grep"],
        "fs_*": ["fs_read", "read", "knowledge", "fs_write", "write", "code", "glob", "grep"],
        "web_fetch": ["web_fetch", "web_search"],
    },
    "devin_cli": {
        # Devin's publicly documented core tool names are lowercase:
        # read, edit, grep, glob, exec.  The CLI treats --allowed-tools as an
        # auto-approval list, so we map CAO vocabulary to these canonical names.
        "execute_bash": ["exec"],
        "fs_read": ["read"],
        "fs_write": ["edit"],
        "fs_list": ["glob", "grep"],
        "fs_*": ["read", "edit", "grep", "glob"],
    },
    # Antigravity CLI (agy) shares Google's gemini-style tool vocabulary
    # (write_file/read_file/run_shell_command/...). Restrictions are enforced
    # softly via the injected security prompt (see SOFT_ENFORCEMENT_PROVIDERS).
    "antigravity_cli": {
        "execute_bash": ["run_shell_command"],
        "fs_read": ["read_file", "list_directory", "search_file_content", "glob"],
        "fs_write": ["write_file", "replace"],
        "fs_list": ["list_directory", "glob", "search_file_content"],
        "fs_*": [
            "read_file",
            "write_file",
            "replace",
            "list_directory",
            "search_file_content",
            "glob",
        ],
        "web_fetch": ["web_fetch", "google_web_search"],
    },
}

# Complete set of all native tools per provider (used to compute disallowed set).
ALL_NATIVE_TOOLS: Dict[str, Set[str]] = {}
for _provider, _mapping in TOOL_MAPPING.items():
    tools: Set[str] = set()
    for _native_list in _mapping.values():
        tools.update(_native_list)
    ALL_NATIVE_TOOLS[_provider] = tools

# Claude Code built-ins that no CAO grant maps to, removed from every
# restricted Claude Code session whatever its grant. They are Claude Code's
# own coordination channels, and each one does a job CAO already does through
# its own tools, outside CAO's view:
# - SendMessage / ListAgents / SendFile / FetchInboxMessage: Claude Code's own
#   agent messaging. It reaches Claude Code subagents and teammates, other
#   local Claude sessions on the machine and the account's cloud sessions,
#   not CAO terminals. A CAO helper that replied with SendMessage instead of
#   CAO's send_message lost its answer ("Not sent — no agent named '<id>' is
#   reachable"), and a restricted agent could ask an unrestricted session to
#   act for it. CAO's MCP send_message (`mcp__cao-mcp-server__send_message`)
#   is not affected: a Claude Code deny matches by exact name, a legacy alias,
#   a `*` glob or an `mcp__<server>` prefix, and every name here is a bare
#   built-in name (no `*`, `_` or `mcp__`), so none can reach it.
# - Workflow: deterministic multi-subagent orchestration. It starts
#   subagents, the route by which a restricted agent escaped through Agent
#   (the execute_bash note above), and it duplicates CAO's own workflows.
# - CronCreate / CronDelete / CronList / ScheduleWakeup: prompts the session
#   schedules for itself to run later, after CAO has seen the turn end.
# - RemoteTrigger: scheduled cloud agent routines.
# - EnterWorktree / ExitWorktree: create a git worktree and move the session
#   out of the working directory CAO launched it in.
# - TeamCreate / TeamDelete: agent teams. Claude Code 2.1.318 lists both as
#   removed (a deny rule naming them only writes a debug-log line); earlier
#   builds that had teams expose them.
# The subagent tool itself (Agent/Task) still follows execute_bash above.
# "*" (unrestricted) keeps everything: get_disallowed_tools returns [] first.
ALWAYS_DISALLOWED: Dict[str, Tuple[str, ...]] = {
    "claude_code": (
        "SendMessage",
        "ListAgents",
        "SendFile",
        "FetchInboxMessage",
        "Workflow",
        "CronCreate",
        "CronDelete",
        "CronList",
        "ScheduleWakeup",
        "RemoteTrigger",
        "EnterWorktree",
        "ExitWorktree",
        "TeamCreate",
        "TeamDelete",
    ),
}

# Claude Code built-ins an EPHEMERAL Claude Code helper never gets, whatever its
# grant. A helper is a one-shot worker that CAO sized:
# the end of its turn is its answer, and it answers its creator with
# send_message. Each of these works against that:
# - Agent / Task (the subagent tool) and Monitor: native subagents run at a
#   model and effort CAO did not choose, can be any of the operator's native
#   Claude Code agents, and run in the background; Monitor wakes the session
#   later. Either can still be working after the helper's answer is due.
# - Skill: the operator's native skill catalog, and a skill can run as a forked
#   subagent. A helper's profile says ``skills: []``; CAO skills stay reachable
#   through the load_skill MCP tool.
# - AskUserQuestion / EnterPlanMode / ExitPlanMode: dialogs that wait for a
#   person. A helper has no user, only its creator, so a dialog in its pane is a
#   silent stall.
# Installed Claude Code profiles do not get this list (Agent, Task and Monitor
# keep following execute_bash for them), and neither does any other provider.
# The flag that selects it is set by create_terminal from the launch's ephemeral
# binding, the fact that marks the terminal ephemeral, and passed through the
# provider manager; it is never read from the profile text.
EPHEMERAL_ALWAYS_DISALLOWED: Dict[str, Tuple[str, ...]] = {
    "claude_code": (
        "Agent",
        "Task",
        "Monitor",
        "Skill",
        "AskUserQuestion",
        "EnterPlanMode",
        "ExitPlanMode",
    ),
}


def _get_role_defaults(role: str) -> List[str] | None:
    """Look up allowedTools for a role: settings.json first, then the built-ins.

    Operator configuration outranks shipped defaults, the same rule by which an
    explicit ``allowedTools`` outranks ``role``. The order matters when a name
    exists in both places: a saved ``workflow_scout`` policy of ``["fs_read",
    "fs_list"]`` must keep resolving to that list after CAO ships a built-in of
    the same name, not gain ``execute_bash`` on upgrade. A settings role that
    shadows a built-in is logged by name so the override is visible.

    Every role resolution now reads settings.json, where built-ins used to
    resolve without touching disk; custom roles already paid that read.
    """
    from cli_agent_orchestrator.constants import ROLE_TOOL_DEFAULTS
    from cli_agent_orchestrator.services.settings_service import _load

    settings = _load()
    # Nested format: {"agents": {"roles": {...}}}
    nested = settings.get("agents", {})
    if isinstance(nested, dict) and "roles" in nested and isinstance(nested["roles"], dict):
        custom_roles = nested["roles"]
    else:
        # Legacy flat format: {"roles": {...}}
        custom_roles = settings.get("roles", {})
    if isinstance(custom_roles, dict) and role in custom_roles:
        if role in ROLE_TOOL_DEFAULTS:
            logger.warning(
                f"Role {role!r} is defined in settings.json and shadows the built-in "
                "role of the same name; the settings.json definition is used."
            )
        return list(custom_roles[role])

    if role in ROLE_TOOL_DEFAULTS:
        return list(ROLE_TOOL_DEFAULTS[role])

    return None


def resolve_allowed_tools(
    profile_allowed_tools: List[str] | None,
    role: str | None,
    mcp_server_names: List[str] | None = None,
) -> List[str]:
    """Resolve the effective allowedTools for an agent.

    Resolution order:
    1. profile_allowed_tools (explicit in profile or --allowed-tools CLI)
    2. Role defaults: a custom role from settings.json, else the built-in of that name
    3. Developer defaults when role and allowedTools are both omitted

    An unrecognized role raises ValueError. A typo must not be more
    privileged than omitting the field.

    MCP server names are appended as ``@server_name`` to a list CAO chose, so
    declaring a server in ``mcpServers`` is enough to use it. They are NOT
    appended to an explicit ``profile_allowed_tools``: that list is the
    operator's complete spec, and appending to it meant a profile could not
    withhold a server it had to declare in order to configure (issue #772).
    ``cli/commands/launch.py`` never routed ``--allowed-tools`` through here, so
    the two spellings ``docs/tool-restrictions.md`` calls priority 2 and 3
    resolved the same list to different policies, the lower-priority one being
    the more permissive. An operator who wants the grant names it in the list.
    """
    if profile_allowed_tools is not None:
        allowed = list(profile_allowed_tools)
    elif role:
        role_defaults = _get_role_defaults(role)
        if role_defaults is not None:
            allowed = role_defaults
        else:
            raise ValueError(
                f"Unknown role {role!r}. Define it in settings.json under "
                "'roles', or omit role for developer defaults."
            )
    else:
        # No role, no allowedTools — default to developer (secure default)
        from cli_agent_orchestrator.constants import ROLE_TOOL_DEFAULTS

        allowed = list(ROLE_TOOL_DEFAULTS["developer"])

    # Append MCP server tools if not already present. Skipped for an explicit
    # allowedTools, which is the operator's own list and outranks this default.
    if mcp_server_names and profile_allowed_tools is None and "*" not in allowed:
        for server_name in mcp_server_names:
            tool_ref = f"@{server_name}"
            if tool_ref not in allowed:
                allowed.append(tool_ref)

    return allowed


#: ``@...`` entries that are CAO vocabulary rather than an MCP server reference.
#: ``@builtin`` names a provider's own built-in tool set (see
#: ``opencode_permissions.cao_tools_to_opencode_permission``), so it must never be
#: read as a name — or as a *pattern* — to match a server against. Excluded for
#: both grant sites by the one rule rather than by one of them, which is the
#: drift this helper exists to prevent.
_MCP_REF_VOCABULARY = frozenset({"builtin"})


def granted_mcp_servers(
    allowed_tools: Iterable[str] | None,
    server_names: Iterable[str] | None,
) -> List[str]:
    """Return the CONCRETE MCP server names a CAO allowlist grants.

    The one matching rule shared by every place that turns ``allowedTools`` into
    provider MCP policy — today ``services/install_service.py`` (OpenCode's
    ``agent.<id>.tools`` map) and ``providers/grok_cli.py`` (Grok's
    ``MCPTool(<server>__*)`` rules). ``docs/agent-plugins.md`` documents three
    ways to name a server — ``"*"``, an explicit ``@server-name``, or **a
    matching glob** such as ``@plugin-*`` — and both sites implemented only exact
    membership, so the documented glob authorized nothing. Two independently
    written matchers is exactly the drift that produced that gap, so there is one.

    Three properties are load-bearing:

    * **Expansion is over the concrete names given**, never over the pattern.
      A caller passes the servers actually delivered/configured for this agent
      and gets back a subset of them, so a pattern matching nothing yields
      nothing. Interpolating the pattern into provider policy instead would
      pre-authorize whatever later answered to that name.
    * **Case-sensitive**, via :func:`fnmatch.fnmatchcase`. Plain
      :func:`fnmatch.fnmatch` case-folds wherever ``os.path.normcase`` does, so
      on such a host ``@PLUGIN-*`` would silently widen to ``plugin-tools``.
    * **Exact membership is preserved independently of the glob.** A name equal
      to the reference matches even when it contains characters ``fnmatch``
      treats as syntax (``@srv[1]`` grants a server literally named ``srv[1]``),
      so the previous behaviour is a strict subset of this one.

    This does **not** grant anything on its own and must not be made to: a
    pattern reaches here only because a human wrote it into a profile's
    ``allowedTools``, which is what keeps a plugin install from widening any
    allowlist (issue #573 AC7). ``resolve_allowed_tools`` decides what is in the
    allowlist; this only expands what is already there.

    Args:
        allowed_tools: The resolved CAO allowlist.
        server_names: The concrete server names delivered/configured for this
            agent. Any iterable of names, e.g. an ``mcpServers`` dict.

    Returns:
        The matching concrete names, sorted and deduplicated.
    """
    names = [name for name in (server_names or ()) if isinstance(name, str)]
    if not names:
        return []

    allowed = [entry for entry in (allowed_tools or ()) if isinstance(entry, str)]
    if "*" in allowed:
        # Already means "everything" upstream in ``resolve_allowed_tools``; the
        # expansion must not narrow it.
        return sorted(set(names))

    granted: Set[str] = set()
    for entry in allowed:
        if not entry.startswith("@"):
            continue
        pattern = entry[1:]
        if not pattern or pattern in _MCP_REF_VOCABULARY:
            continue
        granted.update(
            name for name in names if name == pattern or fnmatch.fnmatchcase(name, pattern)
        )
    return sorted(granted)


def split_mcp_reference(entry: str) -> Optional[Tuple[str, Optional[str]]]:
    """``@server`` -> ``("server", None)``; ``@server/tool`` -> ``("server", "tool")``.

    ``None`` for anything that is not an MCP server reference: a bare tool name,
    an empty ``@``, or a vocabulary selector such as ``@builtin`` (which names a
    provider's own built-in set and grants nothing by itself). Both halves may be
    globs, read with the same case-sensitive ``fnmatchcase`` rule
    :func:`granted_mcp_servers` applies to server names.
    """
    if not isinstance(entry, str) or not entry.startswith("@"):
        return None
    body = entry[1:]
    if not body:
        return None
    server, sep, tool = body.partition("/")
    if not server or server in _MCP_REF_VOCABULARY:
        return None
    return server, (tool if sep else None)


def mcp_reference_covers(grant: str, requested: str) -> bool:
    """Whether MCP reference ``grant`` authorizes MCP reference ``requested``.

    The ONE rule for comparing two references, shared by the provider resolvers
    (through :func:`granted_mcp_servers`, which matches concrete names the same
    way) and by the delegation-ceiling comparator (``utils/delegation.py``), so
    what ``@plugin-*`` grants at launch is exactly what it covers when a parent
    delegates it. A grant covers a request when the request's server matches the
    grant's server pattern (exact or ``fnmatchcase``) and either the grant names
    the whole server (no ``/tool`` part) or its tool pattern matches the request's
    tool. A whole-server request is never covered by a per-tool grant. Patterns
    on the requested side match only a grant pattern that matches them
    literally-as-a-name (so ``@*`` covers ``@plugin-*``; ``@plugin-*`` does not
    cover ``@*``). ``@builtin`` is not a reference on either side.
    """
    granted = split_mcp_reference(grant)
    wanted = split_mcp_reference(requested)
    if granted is None or wanted is None:
        return False
    g_server, g_tool = granted
    w_server, w_tool = wanted
    if not _part_covers(g_server, w_server):
        return False
    if g_tool is None:
        return True
    if w_tool is None:
        return False
    return _part_covers(g_tool, w_tool)


_GLOB_META = frozenset("*?[")


def _part_covers(grant_part: str, requested_part: str) -> bool:
    """One reference component (server or tool) of a grant covering a request.

    A CONCRETE requested name is covered when it equals the grant or matches the
    grant pattern (``fnmatchcase``). A PATTERN-SHAPED request (any of ``*``,
    ``?``, ``[``) is a language, not a name, and ``fnmatchcase`` would match it
    as literal text: ``@plugin-?`` would cover ``@plugin-*`` because the
    one-character ``*`` fits ``?``, and the child would then store a ceiling
    wider than its parent's. Pattern inclusion is only decided in the two cases
    that are certain: the grant is the bare ``*`` (every language is a subset)
    or the grant is byte-identical text. Anything else is refused; the operator
    can widen the grant explicitly.
    """
    if requested_part == grant_part:
        return True
    if grant_part == "*":
        return True
    if _GLOB_META & set(requested_part):
        return False
    return fnmatch.fnmatchcase(requested_part, grant_part)


#: The key of CAO's own MCP server in a profile's ``mcpServers``.
CAO_MCP_SERVER_NAME = "cao-mcp-server"

#: The CAO MCP tools a worker answers the terminal that created it through. The
#: tool gate lets a bound terminal call them whatever its allowlist says, because a
#: restricted worker could not report back without them (``CALLBACK_EXEMPT_TOOLS``
#: in ``mcp_server/server.py`` is this set). Each answers upward and grants no
#: authority over another identity.
CAO_CALLBACK_TOOLS: frozenset[str] = frozenset(
    {"answer_user_prompt", "complete_assignment", "send_message", "workflow_return"}
)

#: The task tool a linked worker reports its status through. The tool gate adds it
#: to the callback set only while ``tasks.enabled`` is true
#: (:func:`cao_callback_tools`); with tasks off the tool is not registered and the
#: set stays exactly ``CAO_CALLBACK_TOOLS``. It is not in ``CAO_CALLBACK_REFS``, so
#: a Kiro install list and the delegation ceiling do not change. The tool keeps its
#: own rule: only the task's current assignee may set the status.
CAO_TASK_CALLBACK_TOOLS: frozenset[str] = frozenset({"task_report_status"})


def cao_callback_tools(tasks_enabled: bool) -> frozenset[str]:
    """The tools the CAO MCP gate lets every bound terminal call.

    ``CAO_CALLBACK_TOOLS`` itself while tasks are off, so the gate is the same
    object it was before task records. With tasks on, also
    ``CAO_TASK_CALLBACK_TOOLS``: ``accept`` needs the worker's ``reported_done``,
    which only the assignee can set, so a linked worker without
    ``@cao-mcp-server`` could otherwise never let its task reach ``done``.
    """
    if not tasks_enabled:
        return CAO_CALLBACK_TOOLS
    return CAO_CALLBACK_TOOLS | CAO_TASK_CALLBACK_TOOLS


#: The same tools as per-tool MCP references, ``@cao-mcp-server/<tool>``.
CAO_CALLBACK_REFS: frozenset[str] = frozenset(
    f"@{CAO_MCP_SERVER_NAME}/{tool}" for tool in CAO_CALLBACK_TOOLS
)


def with_cao_callback_tools(allowed: List[str], server_names: Optional[Iterable[str]]) -> List[str]:
    """``allowed`` plus each CAO callback tool it does not grant yet, for a Kiro install.

    Kiro gives an agent only the tools in its installed ``tools`` list, which
    ``cao install`` writes from the allowlist. A profile that pins ``allowedTools``
    without ``@cao-mcp-server`` therefore lost the callback tools on Kiro, though the
    tool gate allows them: a structured workflow step could not call
    ``workflow_return``, and an assigned worker could not call ``send_message``.

    Applied only when the profile declares ``cao-mcp-server`` itself, since the
    tools come from that server. ``*``, and any grant that already covers the whole
    server, are returned unchanged. The added references follow the profile's own
    entries in sorted order, so two installs of the same profile write the same bytes.
    """
    result = list(allowed)
    if CAO_MCP_SERVER_NAME not in set(server_names or ()) or "*" in result:
        return result
    grants = [entry for entry in result if split_mcp_reference(entry) is not None]
    if any(mcp_reference_covers(grant, f"@{CAO_MCP_SERVER_NAME}") for grant in grants):
        return result
    for ref in sorted(CAO_CALLBACK_REFS):
        if not any(mcp_reference_covers(grant, ref) for grant in grants):
            result.append(ref)
    return result


#: Kiro built-ins that ``@builtin`` grants on the ``tools`` axis: the ones that
#: can neither run commands, write files nor reach the network. On Kiro a bare
#: ``@builtin`` in ``tools`` means EVERY built-in, shell included, so it must
#: not pass through as written (the reviewer default would gain a shell).
KIRO_BUILTIN_CHROME: List[str] = ["goal", "introspect", "todo_list"]


def kiro_agent_tools(allowed: List[str]) -> List[str]:
    """Translate a resolved CAO allowlist into Kiro's ``tools`` availability list.

    ``["*"]`` stays ``["*"]``. Otherwise each CAO capability becomes the Kiro
    built-ins it maps to (both spellings, see ``TOOL_MAPPING["kiro_cli"]``),
    ``@builtin`` becomes the harmless chrome only, and any other ``@`` entry
    (``@server`` or ``@server/tool``) passes through: Kiro reads those forms
    itself. An empty allowlist yields an empty ``tools`` list, which in Kiro
    is an agent with no tools -- the deny-everything a profile asked for.
    Sorted, so two installs of the same profile write the same bytes.
    """
    if "*" in allowed:
        return ["*"]
    mapping = TOOL_MAPPING["kiro_cli"]
    tools: Set[str] = set()
    for cao_tool in allowed:
        if cao_tool == "@builtin":
            tools.update(KIRO_BUILTIN_CHROME)
        elif cao_tool.startswith("@"):
            tools.add(cao_tool)
        else:
            tools.update(mapping.get(cao_tool, ()))
    return sorted(tools)


# ---------------------------------------------------------------------------
# Kiro v3 (#1167 Phase 1). Everything below is provisional.
#
# A v3-enabled install writes ONE "universal" agent file that both engines
# load: v2's fields plus ``excludedTools`` and ``permissions``. v3 selects tools
# by id and by tag, and its ``read`` tag also brings ``code``, a tool tagged read
# AND write that the policy layer classes as ``fs_read``, so a ``deny fs_write``
# may not stop it. So:
#
# * ``tools`` holds today's v2 names minus ``read``, plus the v3 ids each
#   granted atom maps to, and never a v3 tag or meta selector beyond the
#   ``write``/``shell``/``subagent`` names v2 already uses for their atoms;
# * ``excludedTools`` removes everything those entries could select on a pinned
#   engine, read worst case, beyond the grant's exact ids (``code`` unless
#   ``fs_write``; always ``knowledge``);
# * the rules allow the grant and deny, unconditionally, every capability
#   outside it; MCP's complement is the one rule with ``exclude``.
# ---------------------------------------------------------------------------

#: The v3 tool ids each CAO atom grants: "the exact set". ``subagent/*`` stands
#: for the per-agent dispatch tools the ``subagent`` tag selects.
KIRO_V3_EXACT_TOOLS: Dict[str, frozenset[str]] = {
    "fs_read": frozenset({"read_file", "list_directory"}),
    "fs_list": frozenset({"file_search", "grep_search"}),
    "fs_write": frozenset({"fs_write", "fs_append", "str_replace", "delete_file", "code"}),
    "execute_bash": frozenset({"execute_bash", "invoke_sub_agent", "subagent/*"}),
    "web_fetch": frozenset({"web_fetch", "remote_web_search"}),
    "@builtin": frozenset({"introspect"}),
}
#: Excluded whatever the grant: ``knowledge`` reads and indexes files (CLI-only,
#: experimental) and no CAO atom maps to it on v3.
KIRO_V3_ALWAYS_EXCLUDED = frozenset({"knowledge"})
#: Never in a universal ``tools`` list: v3 tags wider than any CAO atom, and the
#: meta selectors.
KIRO_V3_FORBIDDEN_SELECTORS = frozenset(
    {
        "*",
        "read",
        "web",
        "spec",
        "context",
        "@builtin",
        "@mcp",
        "@powers",
        "@subagent",
        "@subagent-explicit",
        "@mcp-disclosure",
    }
)
_READ_CAPABILITIES = ("context", "diagnostics", "fs_read", "skill")
#: Capability groups that follow one CAO atom (or, for reads, any read atom).
_KIRO_V3_CAPABILITIES_BY_ATOM: Dict[str, Tuple[str, ...]] = {
    "fs_write": ("fs_write",),
    "execute_bash": ("shell", "subagent"),
    "web_fetch": ("web_fetch", "web_search"),
}
#: Denied whatever the grant: CAO turns on no powers and no workflows.
_KIRO_V3_ALWAYS_DENIED = ("power", "workflow")


def _kiro_v3_atoms(allowed: Iterable[str]) -> Set[str]:
    """The CAO atoms an allowlist grants, ``fs_*`` expanded; MCP refs excluded."""
    atoms: Set[str] = set()
    for entry in allowed:
        if entry == "fs_*":
            atoms.update(("fs_read", "fs_list", "fs_write"))
        elif entry in KIRO_V3_EXACT_TOOLS:
            atoms.add(entry)
    return atoms


def kiro_v3_exact_tools(allowed: List[str]) -> frozenset[str]:
    """The v3 built-in tool ids a grant maps to: its "exact set"."""
    exact: Set[str] = set()
    for atom in _kiro_v3_atoms(allowed):
        exact.update(KIRO_V3_EXACT_TOOLS[atom])
    return frozenset(exact)


def kiro_universal_tools(allowed: List[str]) -> List[str]:
    """The universal file's ``tools``: v2 names minus ``read``, plus the grant's v3 ids.

    ``["*"]`` is refused for v3, not rendered. Sorted, so two installs of
    the same profile write the same bytes.
    """
    if "*" in allowed:
        raise ValueError("an unrestricted ('*') policy cannot be rendered for Kiro v3")
    tools = set(kiro_agent_tools(allowed)) - {"read"}
    tools.update(tool for tool in kiro_v3_exact_tools(allowed) if "/" not in tool)
    return sorted(tools)


def kiro_v3_excluded_tools(
    allowed: List[str], schemas: Iterable["KiroV3EngineSchema"]
) -> List[str]:
    """Everything the universal ``tools`` could select on any pinned engine, beyond the grant."""
    exact = kiro_v3_exact_tools(allowed)
    reachable: Set[str] = set()
    for schema in schemas:
        for entry in kiro_universal_tools(allowed):
            reachable.update(schema.select(entry))
    return sorted((reachable - exact) | KIRO_V3_ALWAYS_EXCLUDED)


def kiro_v3_effective_tools(
    tools: Iterable[str], excluded: Iterable[str], schema: "KiroV3EngineSchema"
) -> frozenset[str]:
    """The built-in ids v3 would expose: select(``tools``) − ``excludedTools`` + always-added.

    The engine's own order (``BM`` in the bundle): select, then remove each
    excluded entry, then add the always-added set. An ``excludedTools`` entry is
    read as removing only the id it names (the narrowest reading).
    """
    selected: Set[str] = set()
    for entry in tools:
        selected.update(schema.select(entry))
    return frozenset((selected - set(excluded)) | schema.always_added)


def kiro_v3_mcp_patterns(allowed: List[str], server_names: Iterable[str]) -> List[str]:
    """The ``mcp`` rule patterns a grant allows: ``server/*`` or ``server/tool``.

    A glob in the server part is expanded over the concrete ``server_names``
    (as ``granted_mcp_servers`` does), never written into the rule, so the rule
    cannot pre-authorize a server that later answers to the pattern.
    """
    names = [name for name in server_names if isinstance(name, str)]
    patterns: Set[str] = set()
    for entry in allowed:
        reference = split_mcp_reference(entry)
        if reference is None:
            continue
        server, tool = reference
        if any(char in _GLOB_META for char in server):
            servers = granted_mcp_servers([f"@{server}"], names)
        else:
            servers = [server]
        for name in servers:
            patterns.add(f"{name}/{tool if tool is not None else '*'}")
    return sorted(patterns)


def kiro_v3_granted_mcp_servers(
    allowed_tools: Iterable[str] | None, server_names: Iterable[str] | None
) -> List[str]:
    """The concrete MCP servers a v3 universal file configures for a grant.

    :func:`granted_mcp_servers`, plus every server a per-tool ref
    (``@server/tool``) names. The v3 file sets ``includeMcpJson: false``, so a
    server it leaves out has no tools at all, and a grant of
    ``@cao-mcp-server/send_message`` would lose ``send_message`` on v3 while v2
    keeps it. The file's rules still allow only the named tools
    (:func:`kiro_v3_mcp_patterns`) and deny every other one. A ref with an empty
    tool part names no tool and configures nothing.

    v3 only: OpenCode and Grok keep :func:`granted_mcp_servers`, which grants a
    server only by a whole-server ref.
    """
    names = [name for name in (server_names or ()) if isinstance(name, str)]
    allowed = [entry for entry in (allowed_tools or ()) if isinstance(entry, str)]
    granted = set(granted_mcp_servers(allowed, names))
    for entry in allowed:
        reference = split_mcp_reference(entry)
        if reference is None or not reference[1]:
            continue
        granted.update(granted_mcp_servers([f"@{reference[0]}"], names))
    return sorted(granted)


def kiro_v3_rules(allowed: List[str], server_names: Iterable[str]) -> List[Dict[str, Any]]:
    """The universal file's ``permissions.rules`` for a grant.

    Only ``allow`` and ``deny``; no meta capability, no ``sandbox_network``.
    Allows first, then denies, each sorted by capability and then pattern.
    """
    if "*" in allowed:
        raise ValueError("an unrestricted ('*') policy cannot be rendered for Kiro v3")
    atoms = _kiro_v3_atoms(allowed)
    allowed_caps: Set[str] = set()
    denied_caps: Set[str] = set(_KIRO_V3_ALWAYS_DENIED)
    if atoms & {"fs_read", "fs_list"}:
        allowed_caps.update(_READ_CAPABILITIES)
    else:
        denied_caps.update(_READ_CAPABILITIES)
    for atom, capabilities in _KIRO_V3_CAPABILITIES_BY_ATOM.items():
        (allowed_caps if atom in atoms else denied_caps).update(capabilities)

    allows: List[Tuple[str, str, Dict[str, Any]]] = [
        (capability, "", {"capability": capability, "effect": "allow"})
        for capability in allowed_caps
    ]
    denies: List[Tuple[str, str, Dict[str, Any]]] = [
        (capability, "", {"capability": capability, "effect": "deny"}) for capability in denied_caps
    ]
    patterns = kiro_v3_mcp_patterns(allowed, server_names)
    for pattern in patterns:
        allows.append(
            ("mcp", pattern, {"capability": "mcp", "match": [pattern], "effect": "allow"})
        )
    if patterns:
        # An unconditional mcp deny would beat the allows (deny overrides), so
        # the one conditional rule denies everything except the grant.
        complement = {"capability": "mcp", "match": ["*"], "exclude": patterns, "effect": "deny"}
        denies.append(("mcp", "*", complement))
    else:
        denies.append(("mcp", "", {"capability": "mcp", "effect": "deny"}))
    return [rule for _, _, rule in sorted(allows, key=lambda r: r[:2])] + [
        rule for _, _, rule in sorted(denies, key=lambda r: r[:2])
    ]


def get_disallowed_tools(provider: str, allowed: List[str]) -> List[str]:
    """Given CAO allowedTools, return provider-native tool names to BLOCK.

    Args:
        provider: Provider name (e.g., "claude_code", "copilot_cli", "kiro_cli")
        allowed: List of CAO tool names that are ALLOWED

    Returns:
        List of provider-native tool names that should be BLOCKED: every
        mapped native tool the grant does not cover, plus the provider's
        ``ALWAYS_DISALLOWED`` built-ins, which no grant short of ``"*"`` keeps.
    """
    if "*" in allowed:
        return []

    mapping = TOOL_MAPPING.get(provider)
    if not mapping:
        return []

    # Collect all native tools that are allowed
    allowed_native: Set[str] = set()
    for cao_tool in allowed:
        if cao_tool.startswith("@"):
            # MCP server references don't map to native tools
            continue
        if cao_tool in mapping:
            allowed_native.update(mapping[cao_tool])

    # Everything in ALL_NATIVE_TOOLS that is NOT allowed should be blocked
    all_tools = ALL_NATIVE_TOOLS.get(provider, set())
    disallowed = (all_tools - allowed_native) | set(ALWAYS_DISALLOWED.get(provider, ()))
    return sorted(disallowed)


def copilot_tool_rules(allowed: List[str]) -> Tuple[List[str], List[str], bool]:
    """Copilot CLI's ``--deny-tool`` kinds and ``--excluded-tools`` names for a grant,
    and whether the grant turns off Copilot's built-in MCP servers.

    The provider's command and the ``cao launch`` summary both use this, so the
    summary names what the launch blocks. Copilot's ``url`` kind also covers URL
    access by shell commands. On the other providers a shell grant keeps URL
    access, so a grant that keeps ``shell`` hides only the ``web_fetch`` tool.
    Neither rule reaches MCP tools, so a grant without ``web_fetch`` also turns
    off the built-in MCP servers.
    """
    denied = get_disallowed_tools("copilot_cli", allowed)
    if "url" not in denied:
        return denied, [], False
    if "shell" not in denied:
        return [tool for tool in denied if tool != "url"], ["web_fetch"], True
    return denied, [], True


def get_launch_disallowed_tools(
    provider: str, allowed: Optional[List[str]], *, ephemeral: bool = False
) -> List[str]:
    """The provider-native deny list for one launch.

    An installed launch (``ephemeral=False``) gets exactly what it always got:
    :func:`get_disallowed_tools` for a restricted grant, and nothing for ``None``
    or a ``"*"`` grant. An ephemeral helper also gets the provider's
    ``EPHEMERAL_ALWAYS_DISALLOWED`` built-ins, whatever its grant. Sorted and
    without duplicates, so a name both lists hold appears once.
    """
    cut: Set[str] = set()
    if allowed is not None and "*" not in allowed:
        cut.update(get_disallowed_tools(provider, allowed))
    if ephemeral:
        cut.update(EPHEMERAL_ALWAYS_DISALLOWED.get(provider, ()))
    return sorted(cut)


def get_allowed_tools(provider: str, allowed: List[str]) -> List[str]:
    """Return native tools explicitly granted by a CAO allowlist.

    Unlike :func:`get_disallowed_tools`, this is used where a provider has a
    deny-by-default permission mode and must receive affirmative native rules
    for every CAO capability it is allowed to use.
    """
    if "*" in allowed:
        return sorted(ALL_NATIVE_TOOLS.get(provider, set()))

    mapping = TOOL_MAPPING.get(provider)
    if not mapping:
        return []

    allowed_native: Set[str] = set()
    for cao_tool in allowed:
        if cao_tool in mapping:
            allowed_native.update(mapping[cao_tool])
    return sorted(allowed_native)


def tool_constraint_instruction(allowed: List[str]) -> str:
    """The tool sentence injected into a soft-enforcement provider's prompt.

    One rule for the providers in ``SOFT_ENFORCEMENT_PROVIDERS``, which have no
    native restriction mechanism and carry their policy as prompt text. Six
    call sites wrote this sentence by hand and five of them built it by joining
    the list, so an empty ``allowed`` produced "You only have access to these
    tools: " with nothing after the colon. An empty list is a deliberate
    deny-all and has to say so in words.

    Callers own the surrounding whitespace, which differs between them, and are
    responsible for the ``is not None`` and ``"*"`` checks: this is the wording,
    not the policy.
    """
    if not allowed:
        return "You may not use any tools. Do not attempt to call one."
    return f"You only have access to these tools: {', '.join(allowed)}"


def format_tool_summary(allowed: List[str]) -> str:
    """Format allowedTools into a human-readable summary for the confirmation prompt.

    Returns:
        A string like "execute_bash, fs_read, @cao-mcp-server"
    """
    if "*" in allowed:
        return "ALL TOOLS (unrestricted)"
    return ", ".join(allowed)
