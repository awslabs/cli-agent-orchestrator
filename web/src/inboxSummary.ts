import type { TerminalMeta } from './api'
import { formatRelativeTime } from './time'

export function pendingInboxSummary(terminal: TerminalMeta) {
  const count = terminal.pending_inbox_count ?? 0
  const age = count > 0 ? formatRelativeTime(terminal.oldest_pending_inbox_at, 60) : ''
  const label = count > 0
    ? `${count} pending message${count === 1 ? '' : 's'}`
    : 'No pending messages'
  return { count, age, label: age ? `${label}, oldest ${age}` : label }
}
