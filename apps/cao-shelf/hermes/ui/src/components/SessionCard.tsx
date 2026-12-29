import { Badge, Button, Input, StatusDot } from '@hermes/plugin-sdk'
import { useContext, useState } from 'react'
import { helperName } from 'shelf-core-ui/format'
import { deliveryText } from 'shelf-core-ui/logic/answers'
import { MACHINE_TEXT } from '../shared/machines'
import { MAX_CHIPS } from 'shelf-core-ui/logic/shelf'
import type { Session, Terminal } from 'shelf-core-ui/types'
import { messageOf } from '../api'
import { useShelfCtx } from '../context'
import { StopScopeContext, askKey, askSlot, useDraft, usePageOwner, usePanel } from '../owner'
import { resultUnknown } from '../rpc'
import { machineOf } from '../starts'
import { AnswerBox } from './AnswerBox'
import { HistoryDrawer } from './HistoryDrawer'
import { StopDialog } from './StopDialog'

// terminal status to the Hermes StatusDot tone (the host kit's own words)
const TONE: Record<string, string> = {
  processing: 'good',
  waiting_user_answer: 'warn',
  error: 'bad',
  completed: 'muted',
  idle: 'muted',
  unknown: 'muted',
}

export function SessionCard({ session, onNotice }: {
  session: Session
  onNotice: (msg: string) => void
}) {
  const { api, disabledReason } = useShelfCtx()
  // where the page has the multi-machine door, the page owner holds the Stop from the moment it is
  // pressed (its plan read too), so a poll, a roster change or a change of page kind that takes this
  // card away does not take the operation or its answer with it; one Stop at a time
  const scope = useContext(StopScopeContext)
  const owner = usePageOwner()
  const held = scope && owner ? { scope, owner } : null
  const busyStop = held?.owner.stopping
  const stopOff = disabledReason || (busyStop === 'planning' ? MACHINE_TEXT.stopPlanning : busyStop ? MACHINE_TEXT.stopBusy : null)
  const [busy, setBusy] = useState(false)
  const [plan, setPlan] = useState<Record<string, unknown> | null>(null)
  // held by the page owner, so a poll that moves this card to another tier keeps it open
  const [hist, toggleHist] = usePanel(`history\n${session.name}`)
  const conductor = session.conductor
  // the Ask draft, held by the page owner under a known route (`useDraft`), so a switch between one
  // machine and several keeps it; and an Ask on its way, held by the owner for the card's machine
  // (`askKey`), so the card of the other page kind offers no second Ask until it settles. Without
  // either: the card's own state, as on main.
  const [text, setText] = useDraft(session.name, askSlot(conductor?.id ?? ''), 'ask')
  const machine = machineOf(api)
  const setAsking = owner?.setAsking
  const pendingKey = setAsking && machine !== undefined && conductor ? askKey(machine, session.name, conductor.id) : null
  const asking = pendingKey !== null && owner!.asking.has(pendingKey)
  const stale = session.tier === 'stale'
  const waiting = [conductor as Terminal | null, ...(session.helpers || [])].filter(
    (t): t is Terminal => t != null && t.status === 'waiting_user_answer'
  )

  const ask = () => {
    if (!conductor || !text.trim() || asking) return
    // the box stays editable while the ask runs: only the text that was sent is cleared, never a
    // newer draft typed meanwhile
    const sent = text
    const clearSent = () => setText(now => (now === sent ? '' : now))
    const key = pendingKey
    const pending = (on: boolean) => (key && setAsking ? setAsking(key, on) : setBusy(on))
    pending(true)
    api.ask(session.name, { message: sent.trim(), conductor_id: conductor.id })
      .then(res => {
        onNotice(deliveryText(res.delivery ?? '', session.name))
        clearSent()
      })
      .catch(err => {
        onNotice(messageOf(err))
        if (resultUnknown(err)) clearSent() // it may have been sent: no blind resend
      })
      .finally(() => pending(false))
  }

  const stop = () => {
    if (held) {
      held.owner.beginStop({ key: held.scope.key, label: held.scope.label, api, session, gone: held.scope.gone })
      return
    }
    // a Desktop without the multi-machine door: the card's own dialog, as on main
    setBusy(true)
    api.stopPlan({ scope: 'named', sessions: [session.name] })
      .then(res => setPlan(res as unknown as Record<string, unknown>))
      .catch(err => onNotice(messageOf(err)))
      .finally(() => setBusy(false))
  }

  return (
    <div
      className={`flex flex-col gap-2 rounded-[4px] p-3 shadow-[inset_0_0_0_1px_var(--ui-stroke-secondary)]${stale ? ' opacity-60' : ''}`}
      data-session={session.name}
      data-stale={stale ? 'true' : undefined}
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <StatusDot tone={TONE[conductor?.status ?? ''] || 'muted'} />
          <span className="font-medium">{session.name}</span>
          {session.conductor_missing ? <Badge variant="destructive">no conductor</Badge> : null}
          {conductor ? (
            <span className="text-(--ui-text-tertiary)">
              {conductor.profile || ''} · {conductor.status}
            </span>
          ) : null}
        </div>
        <div className="flex items-center gap-1">
          {/* history is a read, so it stays on while CAO is down; the backend reads the inbox again
              when its cache is older than 15 s, and then the drawer shows that read error */}
          <Button variant="ghost" size="xs" aria-expanded={hist} onClick={toggleHist}>
            {`History${session.history_count == null ? '' : ` (${session.history_count})`}`}
          </Button>
          <Button
            variant="destructiveOutline"
            size="xs"
            disabled={busy || asking || Boolean(stopOff)}
            title={stopOff || undefined}
            onClick={stop}
          >
            Stop…
          </Button>
        </div>
      </div>
      {(session.helpers || []).length ? (
        <div className="flex flex-wrap gap-1">
          {session.helpers.slice(0, MAX_CHIPS).map(h => (
            <Badge
              key={h.id}
              variant={h.orphan ? 'destructive' : h.status === 'waiting_user_answer' ? 'warn' : 'muted'}
            >
              {h.orphan ? 'orphan ' : ''}{helperName(h.label, h.id)} {h.status}
            </Badge>
          ))}
          {session.helpers.length > MAX_CHIPS ? (
            <Badge
              key="more"
              variant="muted"
              title={session.helpers.slice(MAX_CHIPS).map(h => `${h.orphan ? 'orphan ' : ''}${helperName(h.label, h.id)} ${h.status}`).join(', ')}
            >
              +{session.helpers.length - MAX_CHIPS} more
            </Badge>
          ) : null}
        </div>
      ) : null}
      {conductor && !session.conductor_missing ? (
        <div className="flex gap-2">
          <Input
            value={text}
            placeholder="Ask the conductor"
            onChange={(e: React.ChangeEvent<HTMLInputElement>) => setText(e.target.value)}
          />
          <Button
            size="sm"
            disabled={busy || asking || !text.trim() || Boolean(disabledReason)}
            title={disabledReason || undefined}
            onClick={ask}
          >
            Ask
          </Button>
        </div>
      ) : null}
      {hist ? <HistoryDrawer session={session.name} /> : null}
      {waiting.map(t => (
        <AnswerBox key={t.id} session={session.name} terminal={t} onNotice={onNotice} />
      ))}
      {plan ? (
        <StopDialog session={session} plan={plan} onClose={() => setPlan(null)} onNotice={onNotice} />
      ) : null}
    </div>
  )
}
