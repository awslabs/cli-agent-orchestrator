import { EmptyState } from '@hermes/plugin-sdk'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import { type PollTimer, useShelfCore } from 'shelf-core-ui/hooks/useShelf'
import { MACHINE_TEXT, machineNotice, machineView } from 'shelf-core-ui/logic/machines'
import { groupByTier, tierItems } from 'shelf-core-ui/logic/shelf'
import type { ShelfResponse } from 'shelf-core-ui/types'
import { ShelfContext } from '../context'
import { type HostMachine, getHost, retainRoute } from '../machines'
import { SectionHoldContext } from '../useMachines'
import { toRpcShelfError } from '../rpc'
import { SessionCard } from './SessionCard'

const never = () => Promise.reject(new Error(MACHINE_TEXT.notConnected))

/** One machine's part of the page: its name, its status line and its sessions. It has its own
 *  poll and its own `ShelfContext`, so Ask, Answer, Stop and the reads of its cards call this
 *  machine's backend only. The page mounts one per route (`routeKey`). */
export function MachineSection({ routeKey, machine, api, timer, showStale, onReason, onHold, onNotice }: {
  routeKey: string
  machine: HostMachine
  api: ShelfApi | null
  timer: PollTimer
  showStale: boolean
  /** Told why this route's actions are off (null: on; undefined: gone), so Start offers only
   *  routes that can start. */
  onReason: (key: string, reason: string | null | undefined) => void
  /** Told when a dialog of this section opens (+1) or closes (-1), so the page keeps the section. */
  onHold: (key: string, machine: HostMachine, delta: 1 | -1) => void
  onNotice: (msg: string) => void
}) {
  const enabled = machine.reach === 'ready' && api !== null
  const apiFn = useMemo(() => (api ? () => api.shelf(null) : never), [api])
  const { data, error, refresh } = useShelfCore({ apiFn, toError: toRpcShelfError, enabled, timer })
  // What the poll held while this machine could not be read is not shown again when it can: the
  // poll keeps its last answer, and a machine that comes back shows a read (and actions) only once
  // a fresh one answers. Kept while rendering, so no render shows the old read.
  const [held, setHeld] = useState<{ data: unknown; error: unknown }>({ data: null, error: null })
  if (!enabled && (held.data !== data || held.error !== error)) setHeld({ data, error })
  const shelf = enabled && data !== held.data ? (data as ShelfResponse | null) : null
  const view = machineView(machine, shelf, enabled && error !== held.error ? error : null)
  const { id, label } = machine

  useEffect(() => onReason(routeKey, view.disabledReason), [routeKey, view.disabledReason, onReason])
  useEffect(() => () => onReason(routeKey, undefined), [routeKey, onReason])

  // the route's socket stays open while it can be read, so each poll does not dial it again; a
  // machine that is not connected is never retained (that would open it). The route is this
  // section's for its whole life: the page mounts another section for another route.
  const [route] = useState(machine.route)
  useEffect(() => retainRoute(getHost(), enabled ? route : null), [route, enabled])

  const announce = useCallback((msg: string) => onNotice(machineNotice(label, msg)), [label, onNotice])
  const ctx = useMemo(() => (api ? {
    api,
    disabledReason: view.disabledReason,
    reasonId: undefined,
    announce,
    refresh,
    now: new Date().toISOString(),
  } : null), [api, view.disabledReason, announce, refresh])

  // While a dialog of this section is open, its cards stay (the last ones shown), so the dialog and
  // an action in flight keep their answer; the context's reason keeps new actions off meanwhile.
  const [holds, setHolds] = useState(0)
  // the machine a hold opens on, read when the dialog opens: the hold must keep one identity while
  // the section shows (a new hold per new machine object would release and take it again)
  const machineNow = useRef(machine)
  useEffect(() => { machineNow.current = machine })
  const hold = useCallback(() => {
    const on = machineNow.current
    setHolds(n => n + 1)
    onHold(routeKey, on, 1)
    let done = false
    return () => {
      if (done) return
      done = true
      setHolds(n => n - 1)
      onHold(routeKey, on, -1)
    }
  }, [routeKey, onHold])
  const sectionHold = useMemo(() => ({ hold, off: enabled ? null : view.disabledReason }), [hold, enabled, view.disabledReason])
  const showing = shelf && view.showSessions ? shelf : null
  const [lastShown, setLastShown] = useState<ShelfResponse | null>(null)
  if (showing && showing !== lastShown) setLastShown(showing)
  const cards = showing ?? (holds > 0 ? lastShown : null)

  const sessions = (cards && cards.sessions) || []
  const visible = sessions.filter(s => showStale || s.tier !== 'stale')
  const groups = visible.length > 0 ? groupByTier(visible) : null

  return (
    <section className="flex flex-col gap-2" aria-label={label} data-machine={id}>
      <div>
        <div className="font-medium">{label}</div>
        <div className="text-(--ui-text-tertiary)" data-machine-status={id}>{view.line}</div>
        {shelf && shelf.counts && view.showSessions ? (
          <div className="text-(--ui-text-tertiary)">
            {tierItems(shelf).map(([, tier, n]) => `${tier}: ${n || 0}`).join(' · ')}
          </div>
        ) : null}
      </div>
      {shelf && shelf.stale_snapshot && shelf.last_good_at && view.showSessions ? (
        <div className="text-(--ui-text-secondary)">{MACHINE_TEXT.lastRead}</div>
      ) : null}
      {ctx && cards ? (
        groups ? (
          <SectionHoldContext.Provider value={sectionHold}>
          <ShelfContext.Provider value={ctx}>
            {tierItems(cards).filter(([tier]) => showStale || tier !== 'stale').map(([tier, tierLabel]) => {
              const rows = groups[tier]
              if (!rows.length) return null
              return (
                <div key={tier} className="flex flex-col gap-2">
                  <div className="text-xs font-medium text-(--ui-text-tertiary)">{tierLabel}</div>
                  {rows.map(session => (
                    <SessionCard key={session.name} session={session} onNotice={announce} />
                  ))}
                </div>
              )
            })}
          </ShelfContext.Provider>
          </SectionHoldContext.Provider>
        ) : (
          <EmptyState title={MACHINE_TEXT.noSessions} />
        )
      ) : null}
    </section>
  )
}
