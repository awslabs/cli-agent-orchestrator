import { tierItems, type TierKey, type TierVisibility } from 'shelf-core-ui/logic/shelf'
import type { ShelfResponse } from 'shelf-core-ui/types'
import { Button } from './Button'

export type { TierKey, TierVisibility } from 'shelf-core-ui/logic/shelf'

export function TierToggles({ data, visible, onToggle }: { data: ShelfResponse; visible: TierVisibility; onToggle: (k: TierKey) => void }) {
  const items = tierItems(data)
  return (
    <div className="cs-tiers" role="group" aria-label="Tiers to show">
      {items.map(([k, label, n]) => (
        <Button key={k} className="cs-tier" aria-pressed={visible[k]} onClick={() => onToggle(k)}>
          {label} <b>{n}</b>
          {k === 'stale' && !visible.stale ? ' (hidden)' : ''}
        </Button>
      ))}
    </div>
  )
}

export function HonestLine({ data }: { data: ShelfResponse }) {
  const s = data.counts.by_status
  return (
    <p className="cs-honest">
      <b>{data.counts.terminals}</b> terminals: <b>{s.processing}</b> processing, <b>{s.waiting_user_answer}</b> waiting for you,{' '}
      {s.error > 0 ? (
        <>
          <b>{s.error}</b> in error,{' '}
        </>
      ) : null}
      {s.completed > 0 ? (
        <>
          <b>{s.completed}</b> completed,{' '}
        </>
      ) : null}
      {s.unknown > 0 ? (
        <>
          <b>{s.unknown}</b> unknown,{' '}
        </>
      ) : null}
      <b>{s.idle}</b> idle. Idle is not running.
    </p>
  )
}
