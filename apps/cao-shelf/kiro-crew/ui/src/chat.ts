import * as sdk from '@kirocrew/app-sdk'

export { relayErrorText, SENTENCES } from 'shelf-core-ui/chat'
export { RELAY_EXPLAIN, RELAY_EXPLAIN_DETAIL, RELAY_EXPLAIN_SUMMARY } from 'shelf-core-ui/logic/relays'

// it calls the host's useChatLauncher through `hook`, which the rule cannot see
// eslint-disable-next-line @eslint-react/no-unnecessary-use-prefix
export function useOpenChat(): ((slotKey: string) => void) | null {
  const hook = sdk.useChatLauncher
  const launcher = hook ? hook() : null
  return launcher ? (slotKey: string) => launcher.openChat({ slotKey }) : null
}

export const RELAY_RISK =
  "A Kiro Crew chat sends your messages to the CAO session and shows its replies. Text from the session reaches the chat's model, so an instruction hidden in it could make the model call a tool the chat has, and an allowed tool runs without asking you. On the claude backend the chat also has your own Claude Code tools and plugins, and on any backend a host plugin can add servers to every agent, for example a credentials server."

export const RELAY_RISK_DETAIL: readonly string[] = [
  "On the kas backend the chat is offered only its four CAO tools (send_session_message, get_terminal_status, read_session_output and get_session_info) and Kiro Crew's wait tool, which only pauses the chat. They run without asking you, and a CAO tool runs for any terminal the model names. No Kiro built-in tool (shell, files, web or sub-agents), no Claude Code setting or plugin and no server from your mcp.json reaches it, except servers that Kiro Crew or a host plugin adds to every agent.",
  "On the claude backend the chat runs with your own Claude Code settings. Besides its four CAO tools and Kiro Crew's wait tool (which only pauses the chat), it can reach your Claude Code plugins, your user-level MCP servers and Claude Code's other built-in tools (for example Read, WebFetch, sub-agents, scheduled tasks and worktrees). Kiro Crew refuses the shell and Claude Code's file-edit tools here; if you enable the Claude Code sandbox, also set sandbox.autoAllowBashIfSandboxed to false, or sandboxed shell commands run without that refusal. A call runs without asking you when your Claude Code settings allow that tool or use auto mode. Sub-agents start without asking and can go on after End relay or Take over. Read plus WebFetch, or any plugin that posts or sends, is enough to send out any file you can read.",
  "On both backends a host plugin can add an MCP server to every agent, this one included: on some installs a credentials server whose tool hands out cloud credentials. Such a tool asks you first unless an allow rule, auto mode or a YOLO grant covers it. In a relay chat, refuse any request for a tool other than the four CAO tools and wait.",
]
