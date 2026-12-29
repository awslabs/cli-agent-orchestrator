import { Badge, StatusDot } from '@hermes/plugin-sdk'
import type { ReactNode } from 'react'
import { helperName } from 'shelf-core-ui/format'
import { statusText, tagVariant } from 'shelf-core-ui/logic/shelf'
import type { Session, Terminal } from 'shelf-core-ui/types'
import { useShelfCtx } from '../context'

/** The Kiro Crew kit's ErrorNotice, which the Hermes kit lacks: nothing without a title or a message. */
export function ErrorNotice({ id, title, message, footer, className }: {
  id?: string
  title?: string
  message?: string | null
  footer?: ReactNode
  className?: string
}) {
  if (!title && !message) return null
  return (
    <div id={id} role="alert" className={`cs-alert${className ? ` ${className}` : ''}`}>
      {title ? <b>{title}</b> : null}
      {message ? <span>{message}</span> : null}
      {footer}
    </div>
  )
}

// terminal status to the Hermes StatusDot tone (the host kit's own words)
const TONE: Record<string, string> = {
  processing: 'good',
  waiting_user_answer: 'warn',
  error: 'bad',
  completed: 'muted',
  idle: 'muted',
  unknown: 'muted',
}

/** A status dot; the status word is always printed next to it. */
export function Dot({ status }: { status: Terminal['status'] }) {
  return <StatusDot tone={TONE[status] || 'muted'} />
}

/** The shared tier tag variant in the Hermes Badge's words; LIVE takes the Badge's own default. */
const BADGE: Record<ReturnType<typeof tagVariant>, string | undefined> = { warn: 'warn', err: 'destructive', ok: undefined, muted: 'muted' }

export const badgeVariant = (s: Session) => BADGE[tagVariant(s)]

/** One helper as Kiro Crew shows it: dot, label, status with age, ORPHAN and (peer). */
export function Chip({ t }: { t: Terminal }) {
  const { now } = useShelfCtx()
  return (
    <li className={`cs-chip${t.orphan ? ' cs-chip-orphan' : ''}`}>
      <Dot status={t.status} />
      <span>{helperName(t.label, t.id)}</span>
      <small>{statusText(t, now)}</small>
      {t.orphan ? <Badge variant="destructive">ORPHAN</Badge> : null}
      {t.role === 'peer' ? <small>(peer)</small> : null}
    </li>
  )
}
