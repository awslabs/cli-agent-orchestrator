import { useEffect, useState } from 'react'
import { helperName } from 'shelf-core-ui/format'
import type { AllHistory as AllHistoryData } from 'shelf-core-ui/types'
import { messageOf } from '../api'
import { useShelfCtx } from '../context'
import { when } from './HistoryDrawer'

/** How many closed helpers the panel lists before it says "and N older". */
export const ALL_HISTORY_SHOWN = 8

/** Every session's closed helpers, newest first. */
export function AllHistory() {
  const { api, now } = useShelfCtx()
  const [d, setD] = useState<AllHistoryData | null>(null)
  const [error, setError] = useState('')
  useEffect(() => {
    let dead = false
    api
      .allHistory()
      .then(r => { if (!dead) setD(r) })
      .catch(e => { if (!dead) setError(messageOf(e) || 'History could not be read.') })
    return () => { dead = true }
  }, [api])
  const sorted = d ? [...d.closed].sort((a, b) => Date.parse(b.last_at) - Date.parse(a.last_at)) : []
  return (
    <div
      className="flex flex-col gap-1 rounded-[4px] p-3 text-xs shadow-[inset_0_0_0_1px_var(--ui-stroke-secondary)]"
      role="region"
      aria-label="All history"
    >
      <div>
        <span className="font-medium">Closed helpers, newest first</span>{' '}
        <span className="text-(--ui-text-tertiary)">(from inbox rows; CAO deleted the terminals)</span>
      </div>
      {error ? <div className="text-destructive">{error}</div> : null}
      {!d && !error ? <div className="text-(--ui-text-tertiary)">Loading…</div> : null}
      {d ? (
        <>
          <ul className="flex flex-col gap-1">
            {sorted.slice(0, ALL_HISTORY_SHOWN).map(c => (
              <li key={`${c.session}/${c.terminal_id}`}>
                <span className="font-medium">{helperName(null, c.terminal_id)}</span> in {c.session}, last message{' '}
                {when(c.last_at, now)} ({c.rows} {c.rows === 1 ? 'row' : 'rows'})
              </li>
            ))}
          </ul>
          {sorted.length > ALL_HISTORY_SHOWN ? (
            <div className="text-(--ui-text-tertiary)">and {sorted.length - ALL_HISTORY_SHOWN} older</div>
          ) : null}
          {sorted.length === 0 ? <div className="text-(--ui-text-tertiary)">none recorded</div> : null}
          {!d.complete ? (
            <div className="text-(--ui-text-tertiary)">
              Some sessions were not read yet or their window was full, so older closed helpers may be missing.
            </div>
          ) : null}
        </>
      ) : null}
    </div>
  )
}
