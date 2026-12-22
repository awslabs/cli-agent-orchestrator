import { ChevronRight } from 'lucide-react'
import type { ShellKey } from '../../router'

// The phone "More" list: every page that has no bottom-bar item of its own.
// Rows are full width and at least 56 px tall.

export interface MoreItem {
  key: ShellKey
  label: string
  description?: string
  icon: React.ReactNode
}

interface MoreScreenProps {
  items: MoreItem[]
  /** True while a save holds the nav lock; every row then refuses. */
  locked: boolean
  onNavigate: (route: ShellKey) => void
}

export function MoreScreen({ items, locked, onNavigate }: MoreScreenProps) {
  return (
    <ul aria-label="More pages" className="divide-y divide-gray-800 overflow-hidden rounded-xl border border-gray-800 bg-gray-900/60">
      {items.map(item => (
        <li key={item.key}>
          <button
            type="button"
            aria-disabled={locked ? true : undefined}
            onClick={() => { if (!locked) onNavigate(item.key) }}
            className={`flex w-full min-h-14 items-center gap-3 px-4 py-3 text-left transition-colors ${
              locked ? 'cursor-not-allowed text-gray-600' : 'text-gray-200 active:bg-gray-800'
            }`}
          >
            <span className="shrink-0 text-gray-400" aria-hidden="true">{item.icon}</span>
            <span className="min-w-0 flex-1">
              <span data-label className="block text-base font-medium">{item.label}</span>
              {item.description && <span className="block truncate text-sm text-gray-500">{item.description}</span>}
            </span>
            <ChevronRight size={18} className="shrink-0 text-gray-600" aria-hidden="true" />
          </button>
        </li>
      ))}
    </ul>
  )
}
