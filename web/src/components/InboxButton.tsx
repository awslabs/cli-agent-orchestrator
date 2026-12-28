import { Mail } from 'lucide-react'
import type { TerminalMeta } from '../api'
import { pendingInboxSummary } from '../inboxSummary'

export function InboxButton({ terminal, onClick, compact = false }: {
  terminal: TerminalMeta
  onClick: () => void
  compact?: boolean
}) {
  const { count, age, label } = pendingInboxSummary(terminal)
  const badgePosition = compact && age ? 'shrink-0' : 'absolute -top-2.5 -right-1'
  return (
    <button
      type="button"
      onClick={onClick}
      className={compact
        ? 'relative flex items-center gap-1 p-1 text-gray-500 hover:text-white bg-gray-800 hover:bg-gray-700 rounded-sm transition-colors'
        : 'relative flex items-center gap-2 px-3 py-1.5 bg-gray-700 hover:bg-gray-600 text-white text-xs font-medium rounded-lg transition-colors'}
      title={compact ? 'Inbox' : 'View inbox'}
      aria-label={count > 0 ? `Inbox: ${label}` : 'Inbox'}
    >
      <Mail size={compact ? 12 : 14} />
      {!compact && 'Inbox'}
      {age && <span className="whitespace-nowrap text-[10px] text-gray-300">Oldest {age}</span>}
      {count > 0 && (
        <span aria-hidden="true" className={`${badgePosition} pointer-events-none flex h-4 min-w-4 items-center justify-center whitespace-nowrap rounded-full bg-red-600 px-1 text-[10px] font-semibold leading-none text-white`}>
          {count}
        </span>
      )}
    </button>
  )
}
