import { Button } from '@hermes/plugin-sdk'
import { tierItems, type TierKey, type TierVisibility } from 'shelf-core-ui/logic/shelf'
import type { ShelfResponse } from 'shelf-core-ui/types'

/** One button per tier with its count; a pressed button shows that tier. */
export function TierToggles({ data, visible, onToggle }: {
  data: ShelfResponse
  visible: TierVisibility
  onToggle: (k: TierKey) => void
}) {
  return (
    <div className="flex flex-wrap gap-1" role="group" aria-label="Tiers to show">
      {tierItems(data).map(([k, label, n]) => (
        <Button
          key={k}
          variant={visible[k] ? undefined : 'outline'}
          size="xs"
          aria-pressed={visible[k]}
          data-tier={k}
          onClick={() => onToggle(k)}
        >
          {`${label}: ${n || 0}`}
          {k === 'stale' && !visible.stale ? ' (hidden)' : ''}
        </Button>
      ))}
    </div>
  )
}

/** The terminal counts by status, so "idle" is never read as "running". */
export function HonestLine({ data }: { data: ShelfResponse }) {
  const s = data.counts.by_status
  if (!s) return null
  const extra: Array<[number, string]> = [
    [s.error, 'in error'],
    [s.completed, 'completed'],
    [s.unknown, 'unknown'],
  ]
  return (
    <div className="text-(--ui-text-tertiary)" data-testid="honest-line">
      {data.counts.terminals} {data.counts.terminals === 1 ? 'terminal' : 'terminals'}: {s.processing} processing, {s.waiting_user_answer} waiting for you,{' '}
      {extra.filter(([n]) => n > 0).map(([n, word]) => `${n} ${word}, `).join('')}
      {s.idle} idle. Idle is not running.
    </div>
  )
}
