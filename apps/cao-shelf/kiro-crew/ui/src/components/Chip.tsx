import { Badge } from '@kirocrew/app-sdk/ui'
import { useShelfCtx } from '../context'
import { statusText } from 'shelf-core-ui/logic/shelf'
import type { Terminal } from 'shelf-core-ui/types'

export { statusText } from 'shelf-core-ui/logic/shelf'

export function Dot({ status }: { status: Terminal['status'] }) {
  // Idle (and unknown) is a hollow dot; the status word is always printed next to it.
  return <i className={`cs-dot cs-dot-${status}`} aria-hidden="true" />
}

export function Chip({ t }: { t: Terminal }) {
  const { now } = useShelfCtx()
  return (
    <li className={`cs-chip${t.orphan ? ' cs-chip-orphan' : ''}`}>
      <Dot status={t.status} />
      <span>{t.label}</span>
      <small>{statusText(t, now)}</small>
      {t.orphan ? <Badge variant="err">ORPHAN</Badge> : null}
      {t.role === 'peer' ? <small>(peer)</small> : null}
    </li>
  )
}
