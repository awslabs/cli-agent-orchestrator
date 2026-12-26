import { Button, EmptyState } from '@hermes/plugin-sdk'
import { useCallback, useMemo, useState } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import type { PollTimer } from 'shelf-core-ui/hooks/useShelf'
import { MACHINE_TEXT, defaultMachine } from 'shelf-core-ui/logic/machines'
import { makeApi } from '../api'
import { getCtx } from '../ctx'
import { type HostMachine, getHost, preferredMachines, restTargets, routeKey, routeRequest } from '../machines'
import { makeRpcApi, withRestFallback } from '../rpc'
import { MachineSection } from './MachineSection'
import { type StartMachine, StartDialog } from './StartDialog'

const PAGE = 'flex h-full flex-col gap-3 overflow-auto p-4 text-sm text-(--ui-text-primary)'

/** The page until the first read of the machines answers. It reads nothing over
 *  `pluginCtx.rest()`, so the page does not change kind under the user. */
export function ReadingMachines() {
  return (
    <div className={PAGE}>
      <EmptyState title={MACHINE_TEXT.reading} />
    </div>
  )
}

/** The page when Hermes Desktop has two or more machines connected: one section per machine, each
 *  read from that machine's own backend, and a Start dialog with a Machine field. */
export function MachinesPage({ machines, timer }: { machines: HostMachine[]; timer: PollTimer }) {
  const [showStale, setShowStale] = useState(false)
  const [notice, setNotice] = useState('')
  const [start, setStart] = useState<{ default: string } | null>(null)
  // why each route's actions are off (null: on); a route that has not reported yet is not startable
  const [reasons, setReasons] = useState<Record<string, string | null>>({})
  const rest = useMemo(() => makeApi(getCtx().rest), [])
  // the adapters of the last render, by machine and route
  const [kept] = useState(() => new Map<string, ShelfApi>())
  // the routes whose section has a dialog open, with the machine it opened on: such a section stays
  // until its dialog closes, also when the machine leaves the roster (it is then not reachable, and
  // Start does not offer it)
  const [held, setHeld] = useState<Record<string, { machine: HostMachine; n: number }>>({})
  const onHold = useCallback((key: string, machine: HostMachine, delta: 1 | -1) => {
    setHeld(prev => {
      const n = (prev[key]?.n ?? 0) + delta
      const next = { ...prev }
      if (n > 0) next[key] = { machine: prev[key]?.machine ?? machine, n }
      else delete next[key]
      return next
    })
  }, [])
  const shown = useMemo(() => {
    const keys = new Set(machines.map(routeKey))
    const gone = Object.entries(held).filter(([key]) => !keys.has(key))
      .map(([, h]) => ({ id: h.machine.id, label: h.machine.label, route: h.machine.route, reach: 'unreachable' as const }))
    return gone.length ? [...machines, ...gone] : machines
  }, [machines, held])

  // One adapter per machine and route, kept across reads of the machines: a change on one machine
  // (its label, its reach, its route) does not give another machine a new adapter, so that
  // machine's poll is not restarted. A new route gets a new adapter.
  const apis = useMemo(() => {
    const host = getHost()
    const next = new Map<string, ShelfApi>()
    for (const m of shown) {
      if (!m.route || !host?.requestProfile) continue
      const key = routeKey(m)
      const route = m.route
      next.set(key, kept.get(key) ?? withRestFallback(makeRpcApi(routeRequest(host, route)), rest, () => restTargets(getHost(), route)))
    }
    kept.clear()
    next.forEach((api, key) => kept.set(key, api))
    return next
  }, [shown, kept, rest])

  const onReason = useCallback((key: string, reason: string | null | undefined) => {
    setReasons(prev => {
      if (reason === undefined) {
        if (!(key in prev)) return prev
        const next = { ...prev }
        delete next[key]
        return next
      }
      return prev[key] === reason && key in prev ? prev : { ...prev, [key]: reason }
    })
  }, [])

  const choices: StartMachine[] = machines.flatMap(m => {
    const key = routeKey(m)
    const api = apis.get(key)
    return api ? [{ id: m.id, key, label: m.label, api, ready: reasons[key] === null }] : []
  })
  const startable = choices.filter(m => m.ready).map(m => m.id)
  const noStart = startable.length === 0

  const openStart = () => {
    // the focused agent's machine, read when the dialog opens; the page never changes the focus
    setStart({ default: defaultMachine(startable, preferredMachines(getHost())) })
  }

  return (
    <div className={PAGE}>
      <div className="flex items-center justify-between gap-2">
        <div className="text-base font-medium">CAO Shelf</div>
        <div className="flex items-center gap-2">
          <Button variant="outline" size="sm" onClick={() => setShowStale(v => !v)}>
            {showStale ? 'Hide stale' : 'Show stale'}
          </Button>
          <Button
            size="sm"
            disabled={noStart}
            title={noStart ? MACHINE_TEXT.noStart : undefined}
            onClick={openStart}
          >
            Start session
          </Button>
        </div>
      </div>
      {notice ? <div className="text-(--ui-text-secondary)">{notice}</div> : null}
      {shown.map(m => {
        const key = routeKey(m)
        // keyed by the route: another profile on the same machine is a new section, so no card,
        // read or action state of the old route carries over
        return (
          <MachineSection
            key={key}
            routeKey={key}
            machine={m}
            api={apis.get(key) ?? null}
            timer={timer}
            showStale={showStale}
            onReason={onReason}
            onHold={onHold}
            onNotice={setNotice}
          />
        )
      })}
      {start ? (
        <StartDialog
          machines={choices}
          defaultMachine={start.default}
          onClose={() => setStart(null)}
          onNotice={setNotice}
        />
      ) : null}
    </div>
  )
}
