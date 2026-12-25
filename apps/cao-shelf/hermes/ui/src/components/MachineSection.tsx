import { EmptyState } from '@hermes/plugin-sdk'
import { useCallback, useEffect, useMemo } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import { type PollTimer, useShelfCore } from 'shelf-core-ui/hooks/useShelf'
import { MACHINE_TEXT, machineNotice, machineView } from 'shelf-core-ui/logic/machines'
import { groupByTier, tierItems } from 'shelf-core-ui/logic/shelf'
import type { ShelfResponse } from 'shelf-core-ui/types'
import { ShelfContext } from '../context'
import type { HostMachine } from '../machines'
import { toRpcShelfError } from '../rpc'
import { SessionCard } from './SessionCard'

const never = () => Promise.reject(new Error(MACHINE_TEXT.notConnected))

/** One machine's part of the page: its name, its status line and its sessions. It has its own
 *  poll and its own `ShelfContext`, so Ask, Answer, Stop and the reads of its cards call this
 *  machine's backend only. */
export function MachineSection({ machine, api, timer, showStale, onReason, onNotice }: {
  machine: HostMachine
  api: ShelfApi | null
  timer: PollTimer
  showStale: boolean
  /** Told why this machine's actions are off (null: on), so Start offers only machines that can start. */
  onReason: (id: string, reason: string | null) => void
  onNotice: (msg: string) => void
}) {
  const enabled = machine.reach === 'ready' && api !== null
  const apiFn = useMemo(() => (api ? () => api.shelf(null) : never), [api])
  const { data, error, refresh } = useShelfCore({ apiFn, toError: toRpcShelfError, enabled, timer })
  const shelf = enabled ? (data as ShelfResponse | null) : null
  const view = machineView(machine, shelf, enabled ? error : null)
  const { id, label } = machine

  useEffect(() => onReason(id, view.disabledReason), [id, view.disabledReason, onReason])

  const announce = useCallback((msg: string) => onNotice(machineNotice(label, msg)), [label, onNotice])
  const ctx = useMemo(() => (api ? {
    api,
    disabledReason: view.disabledReason,
    reasonId: undefined,
    announce,
    refresh,
    now: new Date().toISOString(),
  } : null), [api, view.disabledReason, announce, refresh])

  const sessions = (shelf && view.showSessions && shelf.sessions) || []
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
      {ctx && shelf && view.showSessions ? (
        groups ? (
          <ShelfContext.Provider value={ctx}>
            {tierItems(shelf).filter(([tier]) => showStale || tier !== 'stale').map(([tier, tierLabel]) => {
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
        ) : (
          <EmptyState title={MACHINE_TEXT.noSessions} />
        )
      ) : null}
    </section>
  )
}
