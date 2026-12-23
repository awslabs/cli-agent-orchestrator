export const NO_CONDUCTOR = 'This session has no conductor, so there is nothing to remote control.'

export const NOT_TOLD =
  'Kiro Crew did not answer, so the chat has not been told the relay ended yet: it keeps relaying until it is. CAO Shelf tells it as soon as Kiro Crew answers.'

export const PENDING_SHORT = 'A tool request is waiting in the relay chat. Deny it unless you expect it.'

export const PENDING_NOTICE =
  'A tool request is waiting in the relay chat. The relay\'s four CAO tools and its wait tool, which only pauses the chat, never ask on the kas backend, nor on claude with the allow rule from the CAO Shelf documentation section "Remote control", so deny this request unless you are on claude, have not added that rule yet, and the chat shows one of those five tools. The name a request shows can be chosen by the model.'

export const RELAY_EXPLAIN =
  'Remote control ties a Kiro Crew chat to one CAO session, so you can talk to that session from the chat.'

export const RELAY_EXPLAIN_SUMMARY = 'What is remote control?'

export const RELAY_EXPLAIN_DETAIL: readonly string[] = [
  "Your messages go to the session's conductor tagged [REMOTE-CONTROL], and its replies come back to the chat. A message that starts with / goes to the session untagged.",
  "The chat's relay agent reads the conductor's replies to judge progress. Idle does not mean done: the conductor can be idle while its helpers are still working. So the agent checks back with pauses between checks, and reports what the conductor said and which helpers are still working.",
  "You can keep typing to the session directly. Your next message from the chat then carries the tag [REMOTE-CONTROL catch-up], and the session opens its reply with a brief of what happened in between.",
  'End relay stops the chat, never the CAO session: the session keeps working.',
  "To start, press Remote control on a session's card, or tick and remote control it when you start a session.",
]
